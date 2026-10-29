import asyncio
import json
import logging
import secrets
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from anthropic import AsyncAnthropic
from fastapi import APIRouter, Depends, FastAPI, HTTPException, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from render import RenderAsync

from app import config
from app.agent import CodeFinished, CodeStarted, TextDelta, run_turn
from app.sandbox import AnalysisSandbox
from app.sessions import Session, SessionLimitError, SessionStore, SandboxFactory, safe_upload_name

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger(__name__)

bearer = HTTPBearer(auto_error=False)


def require_token(credentials: HTTPAuthorizationCredentials | None = Depends(bearer)) -> None:
    if not config.API_TOKEN:
        raise HTTPException(503, "Set API_TOKEN to use this service.")
    token = credentials.credentials if credentials else ""
    if not secrets.compare_digest(token.encode(), config.API_TOKEN.encode()):
        raise HTTPException(401, "Missing or wrong bearer token.", headers={"WWW-Authenticate": "Bearer"})


class MessageIn(BaseModel):
    message: str = Field(min_length=1, max_length=10_000)


def create_app(
    create_sandbox: SandboxFactory | None = None,
    anthropic: AsyncAnthropic | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if create_sandbox is None:
            render = RenderAsync()
            app.state.store = SessionStore(lambda: AnalysisSandbox.create(render))
        else:
            app.state.store = SessionStore(create_sandbox)
        app.state.anthropic = anthropic or AsyncAnthropic()
        reaper = asyncio.create_task(close_idle_sessions(app.state.store))
        yield
        reaper.cancel()
        with suppress(asyncio.CancelledError):
            await reaper
        await app.state.store.close_all()

    app = FastAPI(title="data-analyst", lifespan=lifespan)

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"ok": True}

    router = APIRouter(dependencies=[Depends(require_token)])

    def get_session(session_id: str) -> Session:
        session = app.state.store.get(session_id)
        if not session:
            raise HTTPException(404, "Session not found. Start a new one.")
        return session

    @router.post("/api/sessions", status_code=201)
    async def create_session() -> dict:
        try:
            session = app.state.store.create()
        except SessionLimitError as error:
            raise HTTPException(429, str(error))
        return {"id": session.id}

    @router.delete("/api/sessions/{session_id}", status_code=204)
    async def delete_session(session_id: str) -> None:
        await app.state.store.close(session_id)

    @router.post("/api/sessions/{session_id}/files", status_code=201)
    async def upload_file(file: UploadFile, session: Session = Depends(get_session)) -> dict:
        if not (file.filename or "").lower().endswith(".csv"):
            raise HTTPException(400, "Upload a .csv file.")
        name = safe_upload_name(file.filename)
        with tempfile.NamedTemporaryFile(suffix=".csv") as local:
            size = 0
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > config.MAX_UPLOAD_BYTES:
                    raise HTTPException(413, "The file is too large.")
                local.write(chunk)
            local.flush()
            sandbox = await sandbox_or_503(session)
            path = await sandbox.upload(Path(local.name), name)
        if path not in session.new_uploads:
            session.new_uploads.append(path)
        return {"path": path, "bytes": size}

    @router.post("/api/sessions/{session_id}/messages")
    async def send_message(body: MessageIn, session: Session = Depends(get_session)):
        if session.lock.locked():
            raise HTTPException(409, "Wait for the current answer to finish.")
        return StreamingResponse(
            answer(session, body.message),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @router.get("/api/sessions/{session_id}/files/{name}")
    async def get_output(name: str, session: Session = Depends(get_session)) -> FileResponse:
        path = session.output_path(name)
        if not path or not path.exists():
            raise HTTPException(404, "File not found.")
        return FileResponse(path)

    async def answer(session: Session, message: str) -> AsyncIterator[str]:
        async with session.lock:
            try:
                if not session.sandbox_task.done():
                    yield sse("status", {"text": "Starting your sandbox..."})
                sandbox = await session.sandbox()
                prompt = session.upload_note() + message
                turn = run_turn(app.state.anthropic, sandbox, session.history, prompt)
                async for event in turn:
                    match event:
                        case TextDelta(text=text):
                            yield sse("text", {"text": text})
                        case CodeStarted(code=code):
                            yield sse("code", {"code": code})
                        case CodeFinished(exit_code=exit_code, output=output):
                            yield sse("result", {"exit_code": exit_code, "output": output})
                            for name in await session.sync_outputs():
                                url = f"/api/sessions/{session.id}/files/{name}"
                                yield sse("file", {"name": name, "url": url})
                session.new_uploads.clear()
                yield sse("done", {})
            except Exception:
                log.exception("turn failed in session %s", session.id)
                yield sse("error", {"message": "Something went wrong. Check the service logs."})
            finally:
                session.touch()

    app.include_router(router)
    return app


async def sandbox_or_503(session: Session) -> AnalysisSandbox:
    try:
        return await session.sandbox()
    except Exception:
        log.exception("sandbox for session %s failed to start", session.id)
        raise HTTPException(503, "The sandbox failed to start. Start a new session.")


async def close_idle_sessions(store: SessionStore) -> None:
    while True:
        await asyncio.sleep(60)
        try:
            await store.close_idle()
        except Exception:
            log.exception("closing idle sessions failed")


def sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


app = create_app()
