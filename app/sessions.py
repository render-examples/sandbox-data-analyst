import asyncio
import logging
import re
import secrets
import shutil
import tempfile
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app import config
from app.sandbox import AnalysisSandbox

log = logging.getLogger(__name__)

SandboxFactory = Callable[[], Awaitable[AnalysisSandbox]]


class SessionLimitError(Exception):
    pass


@dataclass
class Session:
    id: str
    sandbox_task: asyncio.Task[AnalysisSandbox]
    files_dir: Path
    history: list[dict[str, Any]] = field(default_factory=list)
    new_uploads: list[str] = field(default_factory=list)
    outputs: dict[str, int] = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_active: float = field(default_factory=time.monotonic)

    async def sandbox(self) -> AnalysisSandbox:
        return await asyncio.shield(self.sandbox_task)

    def touch(self) -> None:
        self.last_active = time.monotonic()

    def upload_note(self) -> str:
        """Describe files uploaded since the last answered message, for the next prompt."""
        if not self.new_uploads:
            return ""
        return f"[I uploaded: {', '.join(self.new_uploads)}]\n\n"

    async def sync_outputs(self) -> list[str]:
        """Download new or changed files from /workspace/output. Returns their names."""
        sandbox = await self.sandbox()
        changed = []
        for file in await sandbox.list_outputs():
            if file.size > config.MAX_OUTPUT_FILE_BYTES or self.outputs.get(file.name) == file.size:
                continue
            path = await sandbox.download_output(file.name, self.files_dir / file.name)
            if path.stat().st_size > config.MAX_OUTPUT_FILE_BYTES:
                path.unlink()
                continue
            self.outputs[file.name] = file.size
            changed.append(file.name)
        return changed

    def output_path(self, name: str) -> Path | None:
        if name not in self.outputs:
            return None
        return self.files_dir / name


class SessionStore:
    """In-memory sessions. Each one owns a sandbox until it is closed or goes idle."""

    def __init__(self, create_sandbox: SandboxFactory):
        self._create_sandbox = create_sandbox
        self._sessions: dict[str, Session] = {}
        self._root = Path(tempfile.mkdtemp(prefix="data-analyst-"))

    def create(self) -> Session:
        if len(self._sessions) >= config.MAX_SESSIONS:
            raise SessionLimitError(f"At most {config.MAX_SESSIONS} sessions can be open.")
        session_id = secrets.token_urlsafe(16)
        session = Session(
            id=session_id,
            sandbox_task=asyncio.create_task(self._create_sandbox()),
            files_dir=self._root / session_id,
        )
        self._sessions[session_id] = session
        return session

    def get(self, session_id: str) -> Session | None:
        session = self._sessions.get(session_id)
        if session:
            session.touch()
        return session

    async def close(self, session_id: str) -> None:
        session = self._sessions.pop(session_id, None)
        if not session:
            return
        shutil.rmtree(session.files_dir, ignore_errors=True)
        try:
            sandbox = await session.sandbox_task
        except BaseException:
            return  # Creation failed, and AnalysisSandbox.create cleaned up after itself.
        await sandbox.terminate()

    async def close_idle(self) -> None:
        cutoff = time.monotonic() - config.SESSION_IDLE_SECONDS
        idle = [s.id for s in self._sessions.values() if s.last_active < cutoff and not s.lock.locked()]
        for session_id in idle:
            log.info("closing idle session %s", session_id)
            await self.close(session_id)

    async def close_all(self) -> None:
        await asyncio.gather(*(self.close(s) for s in list(self._sessions)))
        shutil.rmtree(self._root, ignore_errors=True)


def safe_upload_name(filename: str) -> str:
    stem = Path(filename).stem
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-")[:100] or "data"
    return f"{cleaned}.csv"
