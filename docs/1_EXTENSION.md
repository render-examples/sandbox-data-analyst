# Extension guide

The template is meant to be copied and changed. This guide covers the supported changes, roughly from smallest to largest. Each section names the file to edit.

## Change the agent's instructions

Edit [`app/prompt.md`](../app/prompt.md). It's the system prompt, loaded once at startup. Keep the **Your environment** section accurate: it tells the model where files live, that each script is a new process, and that charts belong in `/workspace/output/`. If you change any of those facts in code, change them here too.

Domain knowledge belongs here as well: what your columns mean, which metrics your team uses, and how to format answers.

## Change the model or limits

Set `ANTHROPIC_MODEL` to use a different Claude model. Other limits live in [`app/config.py`](../app/config.py):

| Setting | Default | Controls |
| --- | --- | --- |
| `MAX_TOOL_ROUNDS` | 20 | Model calls per question before the agent stops |
| `CODE_TIMEOUT_SECONDS` | 120 | Wall-clock limit for each script |
| `MAX_TOOL_OUTPUT_CHARS` | 20,000 | Script output sent back to the model; longer output keeps its start and end |
| `MAX_SESSIONS` | 10 | Concurrent sessions, and therefore concurrent sandboxes. Set with an environment variable. |
| `SESSION_IDLE_SECONDS` | 1800 | Idle time before a session and its sandbox are closed. Set with an environment variable. |
| `SANDBOX_IDLE_SUSPEND_SECONDS` | 300 | Idle time before Render suspends a sandbox. The next command wakes it. |
| `SANDBOX_LIFETIME_SECONDS` | 7200 | Backstop: Render terminates the sandbox after this much continuous runtime |
| `MAX_UPLOAD_BYTES`, `MAX_OUTPUT_FILE_BYTES` | 50 MB, 10 MB | Transfer limits in each direction |

## Add Python packages

Add the package to `SANDBOX_PACKAGES` in [`app/config.py`](../app/config.py), and mention it in the prompt so the model knows it can import it. Packages install from PyPI when each sandbox starts, so every package adds startup time.

If a package downloads files from somewhere other than PyPI at install or import time, add that host to `EGRESS` in [`app/sandbox.py`](../app/sandbox.py). Rules are HTTPS-only exact domains, with an optional leftmost wildcard such as `*.example.com`. Don't switch to `allow-all` to make an install work.

## Prebuild the environment

Installing packages at startup is simple but has two costs: each session waits about 15 seconds, and the sandbox needs access to PyPI for its whole life. To remove both, build the environment once and create sessions from it:

- **Custom image:** build an OCI image (`linux/amd64`) with the packages preinstalled, register it with `sandboxes.builds.create`, and pass `build_id` or `build_name` to `sandboxes.create`.
- **Snapshot:** set up one sandbox, capture it with `sandboxes.snapshots.create`, and pass `snapshot_id` to `sandboxes.create`. Snapshots expire, so rebuild them on a schedule with a [cron job](https://render.com/docs/cronjobs).

Either way, change `EGRESS` to `"deny-all"` and remove `_install_packages` from `AnalysisSandbox.create`. See [Render Sandboxes](https://render.com/docs/sandboxes) for the current build and snapshot APIs.

## Accept other file types

The upload route in [`app/main.py`](../app/main.py) accepts only `.csv`, and `safe_upload_name` in [`app/sessions.py`](../app/sessions.py) always produces a `.csv` name. To accept Excel or Parquet files:

1. Allow the extension in `upload_file`, and keep it in `safe_upload_name`.
2. Add the reader package (`openpyxl` or `pyarrow`) to `SANDBOX_PACKAGES`.
3. Mention the new formats in the prompt.

## Add a tool

The agent has one tool, `run_python`, defined in [`app/agent.py`](../app/agent.py). Most capabilities are better added as Python packages or prompt instructions, since the model can already do anything a script can.

Add a separate tool when the work must happen outside the sandbox: querying your database with credentials the sandbox must not hold, or calling an internal API. To add one:

1. Define its schema next to `RUN_PYTHON` and add it to the `tools` list in `run_turn`.
2. In the tool loop, dispatch on `tool_use.name` and produce a `tool_result` for every call.
3. Validate the model's input in the tool: treat it as untrusted, and give the tool only the access it needs.

A common pattern is a `query_warehouse` tool that runs a read-only SQL query in the web service and writes the result into the sandbox as a CSV with `sandbox.upload`, so the model can analyze it with `run_python`.

## Persist sessions

Sessions live in memory in [`app/sessions.py`](../app/sessions.py), which is why the service runs as one instance and a deploy ends every session. To survive restarts and scale out:

1. Store each session's ID, sandbox ID, and conversation history in [Render Postgres](https://render.com/docs/postgresql), and write the history after each successful turn. `run_turn` updates `history` only when a turn succeeds, so a failed turn never leaves a broken conversation.
2. Look up the sandbox by ID with `sandboxes.from_id` instead of holding the `AnalysisSandbox` object. A command or file transfer wakes a suspended sandbox, so a resumed session can keep using it.
3. Replace `session.lock` with a lock that works across instances, such as a [Render Key Value](https://render.com/docs/key-value) key set with `NX` and an expiry.
4. Store output files in object storage instead of the service's local disk, which is ephemeral.

## Run long analyses in the background

A question that takes more than a few minutes shouldn't hold an HTTP connection open. Move `run_turn` into a [Render Workflows](https://render.com/docs/workflows) task: the API starts a task run and returns its ID, and the caller polls for the result. The task gets retries and timeouts, and the sandbox code doesn't change.
