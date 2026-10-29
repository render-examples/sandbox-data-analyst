import pytest

from app import config
from app.agent import CodeFinished, CodeStarted, TextDelta, format_result, run_turn, truncate
from app.sandbox import ExecResult
from tests.fakes import FakeAnthropic, FakeSandbox, code_reply, text_reply


async def collect(turn):
    return [event async for event in turn]


async def test_runs_code_and_returns_result_to_model():
    anthropic = FakeAnthropic([code_reply("print(42)"), text_reply("The answer is 42.")])
    sandbox = FakeSandbox([ExecResult(0, "42\n", "")])
    history = []

    events = await collect(run_turn(anthropic, sandbox, history, "What is it?"))

    assert sandbox.code == ["print(42)"]
    assert events == [
        CodeStarted("print(42)"),
        CodeFinished(0, "exit code: 0\nstdout:\n42\n"),
        TextDelta("The answer is 42."),
    ]
    tool_result = anthropic.requests[1]["messages"][-1]["content"][0]
    assert tool_result["tool_use_id"] == "toolu_1"
    assert tool_result["is_error"] is False
    assert [m["role"] for m in history] == ["user", "assistant", "user", "assistant"]


async def test_failed_code_is_reported_as_tool_error():
    anthropic = FakeAnthropic([code_reply("1/0"), text_reply("Fixed.")])
    sandbox = FakeSandbox([ExecResult(1, "", "ZeroDivisionError")])

    await collect(run_turn(anthropic, sandbox, [], "Go"))

    tool_result = anthropic.requests[1]["messages"][-1]["content"][0]
    assert tool_result["is_error"] is True
    assert "ZeroDivisionError" in tool_result["content"]


async def test_failed_turn_leaves_history_unchanged():
    history = [{"role": "user", "content": "earlier"}, {"role": "assistant", "content": "ok"}]
    anthropic = FakeAnthropic([code_reply("print(1)"), RuntimeError("model unavailable")])

    with pytest.raises(RuntimeError):
        await collect(run_turn(anthropic, FakeSandbox(), history, "Next"))

    assert history == [{"role": "user", "content": "earlier"}, {"role": "assistant", "content": "ok"}]


async def test_stops_after_max_tool_rounds(monkeypatch):
    monkeypatch.setattr(config, "MAX_TOOL_ROUNDS", 2)
    anthropic = FakeAnthropic([code_reply("a"), code_reply("b")])
    history = []

    events = await collect(run_turn(anthropic, FakeSandbox(), history, "Loop"))

    assert "too many steps" in events[-1].text
    assert history[-1]["role"] == "assistant"


def test_format_result_flags_timeouts():
    output = format_result(ExecResult(124, "", ""))
    assert "stopped after" in output


def test_truncate_keeps_both_ends():
    text = "a" * 50 + "b" * 50
    result = truncate(text, 20)
    assert result.startswith("a" * 10)
    assert result.endswith("b" * 10)
    assert "80 characters omitted" in result
