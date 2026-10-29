import json

import httpx
import pytest

from app import config
from app.main import create_app
from app.sandbox import ExecResult
from tests.fakes import FakeAnthropic, FakeSandbox, code_reply, text_reply

TOKEN = "test-token"


@pytest.fixture(autouse=True)
def api_token(monkeypatch):
    monkeypatch.setattr(config, "API_TOKEN", TOKEN)


@pytest.fixture
def sandbox():
    return FakeSandbox(results=[ExecResult(0, "rows: 3\n", "")], outputs={"trend.png": b"PNG"})


@pytest.fixture
def anthropic():
    return FakeAnthropic([code_reply("print(len(df))"), text_reply("There are 3 rows.")])


@pytest.fixture
async def client(sandbox, anthropic):
    async def create_sandbox():
        return sandbox

    app = create_app(create_sandbox=create_sandbox, anthropic=anthropic)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        headers = {"Authorization": f"Bearer {TOKEN}"}
        async with httpx.AsyncClient(transport=transport, base_url="http://test", headers=headers) as client:
            yield client


def parse_events(body: str) -> list[tuple[str, dict]]:
    events = []
    for block in body.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines())
        events.append((lines["event"], json.loads(lines["data"])))
    return events


async def test_requires_token(client):
    missing = await client.post("/api/sessions", headers={"Authorization": ""})
    wrong = await client.post("/api/sessions", headers={"Authorization": "Bearer wrong"})
    assert missing.status_code == 401
    assert wrong.status_code == 401
    assert (await client.get("/healthz", headers={"Authorization": ""})).status_code == 200


async def test_upload_ask_and_fetch_chart(client, sandbox, anthropic):
    session_id = (await client.post("/api/sessions")).json()["id"]

    upload = await client.post(
        f"/api/sessions/{session_id}/files",
        files={"file": ("Q3 sales!.csv", b"a,b\n1,2\n", "text/csv")},
    )
    assert upload.status_code == 201
    assert upload.json()["path"] == "/workspace/data/Q3_sales.csv"
    assert sandbox.uploads["Q3_sales.csv"] == b"a,b\n1,2\n"

    response = await client.post(f"/api/sessions/{session_id}/messages", json={"message": "How many rows?"})
    events = parse_events(response.text)

    assert [name for name, _ in events] == ["code", "result", "file", "text", "done"]
    assert anthropic.requests[0]["messages"][0]["content"].startswith(
        "[I uploaded: /workspace/data/Q3_sales.csv]"
    )
    chart = await client.get(events[2][1]["url"])
    assert chart.content == b"PNG"


async def test_rejects_non_csv_upload(client):
    session_id = (await client.post("/api/sessions")).json()["id"]
    response = await client.post(
        f"/api/sessions/{session_id}/files", files={"file": ("notes.txt", b"hi", "text/plain")}
    )
    assert response.status_code == 400


async def test_unknown_session_and_file(client):
    assert (await client.post("/api/sessions/nope/messages", json={"message": "hi"})).status_code == 404
    session_id = (await client.post("/api/sessions")).json()["id"]
    assert (await client.get(f"/api/sessions/{session_id}/files/secret.png")).status_code == 404


async def test_delete_terminates_sandbox(client, sandbox):
    session_id = (await client.post("/api/sessions")).json()["id"]
    await client.post(f"/api/sessions/{session_id}/files", files={"file": ("a.csv", b"x\n", "text/csv")})

    assert (await client.delete(f"/api/sessions/{session_id}")).status_code == 204
    assert sandbox.terminated


async def test_session_limit(client, monkeypatch):
    monkeypatch.setattr(config, "MAX_SESSIONS", 1)
    assert (await client.post("/api/sessions")).status_code == 201
    assert (await client.post("/api/sessions")).status_code == 429
