# Architecture

This guide walks through the repository in the order a request touches it, then covers the interfaces between the parts and the trust boundaries.

## The shape

```text
 Caller ──HTTP/SSE──▶ Web service (FastAPI)  ──Messages API──▶ Anthropic
                      │  agent loop                              (Claude)
                      │  RENDER_API_KEY, ANTHROPIC_API_KEY
                      │
                      └──Render SDK: exec, copy_to, copy_from──▶ Sandbox (one per session)
                                                                 /workspace/data    uploads
                                                                 /workspace/output  charts
                                                                 no credentials
                                                                 egress: PyPI only
```

Render's guide to running agents calls this pattern **sandbox as tool, with your own harness**. The agent loop runs in your service, and the sandbox is where its actions execute. The alternative, agent in sandbox, runs the whole loop inside the sandbox, so the model key has to go in with it.

## Repository layout

```text
app/
  main.py      HTTP routes, authentication, and the SSE stream
  sessions.py  Session state: sandbox, history, uploads, and downloaded files
  agent.py     The agent loop: Claude, the run_python tool, and the tool results
  sandbox.py   The Render Sandbox wrapper: create, setup, run code, transfer files
  prompt.md    The system prompt
  config.py    Limits and settings
tests/         Unit and API tests with fake Render and Anthropic clients
examples/      Sample data
render.yaml    The Blueprint
```

Dependencies point one way: `main` uses `sessions` and `agent`, and both of those use `sandbox`. Only `sandbox.py` imports the Render SDK, and only `agent.py` talks to the model.

## The request path

### Creating a session

`POST /api/sessions` calls `SessionStore.create`, which assigns a random ID and starts `AnalysisSandbox.create` as a background task. The route returns immediately, so the caller can upload a file while the sandbox starts.

`AnalysisSandbox.create` creates the sandbox with three settings that define its boundary:

- `network_policy=EGRESS`: an allow-list of `pypi.org` and `files.pythonhosted.org`.
- `idle_timeout_seconds=300`: Render suspends the sandbox after five idle minutes. The next command wakes it, with its files intact.
- `timeout_seconds=7200`: Render terminates the sandbox after two hours of continuous runtime, even if this service crashes and never cleans up.

Next, it waits for `running` and installs the packages into a virtual environment at `/opt/analyst`. The default image is Debian, whose system Python refuses `pip install` (PEP 668), so the virtual environment is required. If any step fails, it terminates the sandbox before raising, so a failed start leaves nothing running.

### Uploading a file

`POST /api/sessions/{id}/files` streams the upload to a local temporary file, enforcing the size limit as it reads, then awaits the session's sandbox and copies the file to `/workspace/data/` with `copy_to`. The file name is rewritten to a safe one by `safe_upload_name`. The path is added to `session.new_uploads`, so the next question tells the model which file arrived.

### Answering a question

`POST /api/sessions/{id}/messages` returns a `StreamingResponse` over the `answer` generator, which:

1. Takes the session's lock, so one session answers one question at a time.
2. Awaits the sandbox, emitting a `status` event if it's still starting.
3. Calls `run_turn` with the conversation history and the user's message, prefixed with a note about new uploads.
4. Translates each agent event into an SSE event. After each `CodeFinished`, it calls `session.sync_outputs` to download new charts and emits a `file` event for each.

`run_turn` in `agent.py` is the agent loop:

1. Stream a Claude response with the system prompt, the `run_python` tool, and the messages so far. Yield text as it arrives.
2. If Claude didn't call a tool, the turn is over. Save the messages to `history` and return.
3. Otherwise, run each `run_python` call in the sandbox, yield its code and result, and append the results as a `tool_result` message. Failed scripts are marked `is_error`, so the model knows to fix them.
4. Repeat, up to `MAX_TOOL_ROUNDS`.

The loop works on a copy of the history and writes it back only when the turn completes. If the model call fails or the client disconnects partway, the session's history is unchanged and the next question starts cleanly. Without this, a half-finished turn would leave a `tool_use` with no `tool_result`, and the Messages API would reject every later request.

### Running code

`AnalysisSandbox.run_python` base64-encodes the script, decodes it into `/workspace/.cells/cell_N.py` inside the sandbox, and runs it under `timeout`. Base64 avoids shell-quoting problems, since the script travels inside a `bash -c` command string. Each script is a new process, so a crash or runaway loop can't corrupt later runs, and the timeout bounds every call.

The Render SDK's `exec` streams `SandboxExecOutput` chunks and ends with `SandboxExecExit`. `exec` collects them into an `ExecResult`. A missing exit event leaves `exit_code` as `None`, which counts as a failure.

### Cleaning up

Sandboxes are terminated in four places, from most to least specific:

- `DELETE /api/sessions/{id}` closes the session.
- A background task closes sessions idle longer than `SESSION_IDLE_SECONDS`.
- The FastAPI lifespan closes every session on shutdown.
- Render terminates each sandbox when its `timeout_seconds` expires. This is the only one that covers a crash.

`AnalysisSandbox.terminate` never raises. If Render doesn't confirm the termination within 15 seconds, it logs the sandbox ID and the CLI command to stop it.

## Interfaces

| Interface | Defined in | Contract |
| --- | --- | --- |
| HTTP API and SSE events | `main.py` | See the [API reference](0_QUICKSTART.md#api-reference). |
| `run_turn(client, sandbox, history, message)` | `agent.py` | Yields `TextDelta`, `CodeStarted`, and `CodeFinished`. Updates `history` in place only on success. |
| `AnalysisSandbox` | `sandbox.py` | `create`, `run_python`, `upload`, `list_outputs`, `download_output`, `terminate`. The rest of the app uses only these. |
| `SandboxFactory` | `sessions.py` | An async function that returns a ready `AnalysisSandbox`. Tests pass a fake. |
| `create_app(create_sandbox, anthropic)` | `main.py` | Builds the app with real clients by default, or with fakes for tests. |

## Trust boundaries

Treat everything the model writes, and everything in an uploaded file, as untrusted. The design keeps that content inside the sandbox and treats anything coming out of it as data.

**The sandbox holds no credentials.** The only environment variable it receives is `MPLBACKEND=Agg`. The Render API key creates sandboxes and the Anthropic key calls the model, and both are used only in the web service. Code in the sandbox can read everything in the sandbox, so nothing secret is put there.

**The sandbox can reach only PyPI.** Requests to any other host fail. This stops a script, or a prompt injection hidden in a CSV, from sending data to an arbitrary server. The residual risk is that PyPI stays reachable for the sandbox's whole life, because a policy can't change after creation. [Prebuild the environment](1_EXTENSION.md#prebuild-the-environment) removes it.

**Output from the sandbox is data, not instructions.** File names from `/workspace/output/` must match a strict pattern before the service downloads them, and files over 10 MB are skipped. Downloaded files go only to the session's own temporary directory and are served back only by exact name. The service never executes anything it downloads.

**Sessions are isolated from each other.** Each session has its own sandbox and history, and session IDs are 128-bit random values. There's no per-user identity: anyone with `API_TOKEN` can create sessions. Put the service behind your own authentication before you expose it to users.

**What leaves your infrastructure.** Script output goes to Anthropic as tool results, so any data a script prints is sent to the model provider. Uploaded files themselves aren't sent unless the model prints them.

**Cost is bounded but not capped.** `MAX_SESSIONS`, `MAX_TOOL_ROUNDS`, the code timeout, and the sandbox lifetime bound how much one caller can spend. There's no dollar budget.

## Tests

`uv run pytest` runs everything without network access. `tests/fakes.py` provides `FakeSandbox` and `FakeAnthropic`, which replays scripted model replies:

- `test_agent.py` covers the loop: tool results reach the model, failed scripts are flagged, a failed turn leaves history unchanged, the round limit stops the loop, and output is truncated.
- `test_api.py` covers the HTTP layer: authentication, upload naming, the full SSE event sequence, chart download, session limits, and termination on delete.

The sandbox wrapper itself is exercised by running the service against a real workspace; see [Run it locally](0_QUICKSTART.md#run-it-locally).
