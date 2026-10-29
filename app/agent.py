from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from anthropic import AsyncAnthropic

from app import config
from app.sandbox import AnalysisSandbox, ExecResult

SYSTEM_PROMPT = (Path(__file__).parent / "prompt.md").read_text()

RUN_PYTHON = {
    "name": "run_python",
    "description": (
        "Run a Python 3 script in the sandbox and return its exit code, stdout, and stderr. "
        "Each call is a new process. Files in /workspace persist between calls."
    ),
    "input_schema": {
        "type": "object",
        "properties": {"code": {"type": "string", "description": "The complete Python script."}},
        "required": ["code"],
    },
}


@dataclass
class TextDelta:
    text: str


@dataclass
class CodeStarted:
    code: str


@dataclass
class CodeFinished:
    exit_code: int | None
    output: str


AgentEvent = TextDelta | CodeStarted | CodeFinished


async def run_turn(
    client: AsyncAnthropic,
    sandbox: AnalysisSandbox,
    history: list[dict[str, Any]],
    user_message: str,
) -> AsyncIterator[AgentEvent]:
    """Run one user turn to completion, appending to `history` only if it succeeds."""
    messages = [*history, {"role": "user", "content": user_message}]

    for _ in range(config.MAX_TOOL_ROUNDS):
        async with client.messages.stream(
            model=config.ANTHROPIC_MODEL,
            max_tokens=config.MAX_TOKENS,
            system=SYSTEM_PROMPT,
            tools=[RUN_PYTHON],
            messages=messages,
        ) as stream:
            async for text in stream.text_stream:
                yield TextDelta(text)
            message = await stream.get_final_message()

        messages.append({"role": "assistant", "content": message.content})
        tool_uses = [block for block in message.content if block.type == "tool_use"]
        if message.stop_reason != "tool_use" or not tool_uses:
            history[:] = messages
            return

        results = []
        for tool_use in tool_uses:
            code = str(tool_use.input.get("code", ""))
            yield CodeStarted(code)
            result = await sandbox.run_python(code)
            output = format_result(result)
            yield CodeFinished(result.exit_code, output)
            results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": tool_use.id,
                    "content": output,
                    "is_error": not result.ok,
                }
            )
        messages.append({"role": "user", "content": results})

    messages.append(
        {"role": "assistant", "content": "I stopped because this question took too many steps."}
    )
    history[:] = messages
    yield TextDelta("\n\nI stopped because this question took too many steps.")


def format_result(result: ExecResult) -> str:
    parts = [f"exit code: {result.exit_code}"]
    if result.timed_out:
        parts.append(f"The script was stopped after {config.CODE_TIMEOUT_SECONDS} seconds.")
    if result.stdout:
        parts.append(f"stdout:\n{result.stdout}")
    if result.stderr:
        parts.append(f"stderr:\n{result.stderr}")
    return truncate("\n".join(parts), config.MAX_TOOL_OUTPUT_CHARS)


def truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2
    omitted = len(text) - limit
    return f"{text[:half]}\n... {omitted} characters omitted ...\n{text[-half:]}"
