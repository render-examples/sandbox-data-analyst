from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

from app.sandbox import ExecResult, OutputFile


class FakeSandbox:
    def __init__(self, results: list[ExecResult] | None = None, outputs: dict[str, bytes] | None = None):
        self.id = "sbx-fake"
        self.results = list(results or [])
        self.outputs = outputs or {}
        self.code: list[str] = []
        self.uploads: dict[str, bytes] = {}
        self.terminated = False

    async def run_python(self, code: str) -> ExecResult:
        self.code.append(code)
        return self.results.pop(0) if self.results else ExecResult(0, "", "")

    async def upload(self, local_path: Path, name: str) -> str:
        self.uploads[name] = Path(local_path).read_bytes()
        return f"/workspace/data/{name}"

    async def list_outputs(self) -> list[OutputFile]:
        return [OutputFile(name, len(data)) for name, data in self.outputs.items()]

    async def download_output(self, name: str, destination: Path) -> Path:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(self.outputs[name])
        return destination

    async def terminate(self) -> None:
        self.terminated = True


def text_reply(text: str) -> SimpleNamespace:
    return SimpleNamespace(
        stop_reason="end_turn",
        content=[SimpleNamespace(type="text", text=text)],
    )


def code_reply(code: str, tool_id: str = "toolu_1") -> SimpleNamespace:
    return SimpleNamespace(
        stop_reason="tool_use",
        content=[SimpleNamespace(type="tool_use", id=tool_id, name="run_python", input={"code": code})],
    )


class FakeAnthropic:
    """Replays scripted replies from `messages.stream` and records each request."""

    def __init__(self, replies: list):
        self.replies = list(replies)
        self.requests: list[dict] = []
        self.messages = self

    @asynccontextmanager
    async def stream(self, **request):
        self.requests.append({**request, "messages": list(request["messages"])})
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply

        async def text_stream():
            for block in reply.content:
                if block.type == "text":
                    yield block.text

        async def get_final_message():
            return reply

        yield SimpleNamespace(text_stream=text_stream(), get_final_message=get_final_message)
