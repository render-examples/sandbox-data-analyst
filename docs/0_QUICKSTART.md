# Quickstart

This guide deploys the data analyst, asks it a question, runs it locally, and cleans up. Plan on 10 minutes once you have access.

## Prerequisites

- A Render workspace with [Sandboxes](https://render.com/docs/sandboxes) enabled. Open **+ New** in the Dashboard: if you see **Sandbox Group**, you have access. Sandboxes run in Oregon during the beta.
- A Render API key, from **Account Settings > API Keys**.
- Your workspace ID, which starts with `tea-`, from the top of the workspace's **Settings** page.
- An Anthropic API key.
- `curl` and [`jq`](https://jqlang.org) for the examples below.

The service runs on a paid Starter instance. A free instance would spin down after 15 minutes of inactivity, which closes every open session. Each open session also bills for its sandbox while it runs; see [Render pricing](https://render.com/pricing).

## Deploy to Render

1. Fork this repository, or use the **Deploy to Render** button in the README.
2. In the Render Dashboard, create a Blueprint from the repository. Render reads `render.yaml` and asks for `RENDER_API_KEY`, `RENDER_WORKSPACE_ID`, and `ANTHROPIC_API_KEY`. It generates `API_TOKEN`.
3. Wait for the first deploy to finish. The health check at `/healthz` must pass.
4. Open the service's **Environment** page and copy `API_TOKEN`.

## Ask your first question

Export the service URL and token:

```bash
export API_URL=https://<your-service>.onrender.com
export API_TOKEN=...
AUTH="Authorization: Bearer $API_TOKEN"
```

Create a session. The service starts preparing its sandbox right away:

```bash
SESSION=$(curl -s -X POST -H "$AUTH" $API_URL/api/sessions | jq -r .id)
```

Upload the sample data, 2,159 orders from a fictional software company. The first upload waits for the sandbox to finish starting, which takes about 15 seconds:

```bash
curl -s -H "$AUTH" -F file=@examples/sales.csv $API_URL/api/sessions/$SESSION/files
# {"path":"/workspace/data/sales.csv","bytes":103025}
```

Ask a question. `-N` turns off buffering so you see the stream as it arrives:

```bash
curl -N -H "$AUTH" -H 'content-type: application/json' \
  -d '{"message": "Which region had the highest revenue in 2025? Plot the monthly trend."}' \
  $API_URL/api/sessions/$SESSION/messages
```

You see `code` and `result` events as Claude inspects the file and computes the answer, a `file` event for each chart, `text` events with the answer, and finally `done`. A typical question takes 15 to 40 seconds.

Download a chart by the URL in its `file` event:

```bash
curl -s -H "$AUTH" -o chart.png "$API_URL/api/sessions/$SESSION/files/monthly_revenue_by_region.png"
```

Ask a follow-up in the same session. Claude sees the earlier conversation, and the sandbox still has the uploaded file:

```bash
curl -N -H "$AUTH" -H 'content-type: application/json' \
  -d '{"message": "Break that region down by product."}' \
  $API_URL/api/sessions/$SESSION/messages
```

When you're done, close the session. This terminates its sandbox:

```bash
curl -s -X DELETE -H "$AUTH" $API_URL/api/sessions/$SESSION
```

## API reference

Every route except `/healthz` requires `Authorization: Bearer <API_TOKEN>`.

| Method and path | What it does |
| --- | --- |
| `POST /api/sessions` | Creates a session and starts its sandbox. Returns `201 {"id": ...}`, or `429` if `MAX_SESSIONS` are open. |
| `POST /api/sessions/{id}/files` | Uploads one `.csv` file as multipart field `file`, up to 50 MB. Returns its path in the sandbox. |
| `POST /api/sessions/{id}/messages` | Sends `{"message": "..."}` and streams the answer as server-sent events. Returns `409` if the session is already answering. |
| `GET /api/sessions/{id}/files/{name}` | Downloads a file the agent saved to `/workspace/output/`. |
| `DELETE /api/sessions/{id}` | Closes the session and terminates its sandbox. |
| `GET /healthz` | Returns `{"ok": true}`. |

The message stream sends these events:

| Event | Data |
| --- | --- |
| `status` | `{"text"}`: the sandbox is still starting. |
| `code` | `{"code"}`: a script Claude is about to run. |
| `result` | `{"exit_code", "output"}`: that script's result, as Claude sees it. |
| `file` | `{"name", "url"}`: a new or changed file in `/workspace/output/`. |
| `text` | `{"text"}`: a piece of Claude's answer. |
| `error` | `{"message"}`: the turn failed. The conversation is unchanged, so you can ask again. |
| `done` | `{}`: the answer is complete. |

## Run it locally

Local runs use the same code and create real sandboxes in your workspace. You need [uv](https://docs.astral.sh/uv/).

```bash
cp .env.example .env    # then fill in the keys and choose an API_TOKEN
uv sync
set -a && source .env && set +a
uv run uvicorn app.main:app --reload --port 8000
```

Then follow [Ask your first question](#ask-your-first-question) with `API_URL=http://localhost:8000`.

Stop the server with Ctrl+C so it can terminate its sandboxes. If the process is killed instead, its sandboxes stop on their own after their two-hour lifetime, or you can stop them yourself; see [Clean up](#clean-up).

Run the tests, which use fake Render and Anthropic clients and need no keys:

```bash
uv run pytest
```

## Clean up

The service terminates a session's sandbox when you delete the session, when the session is idle for 30 minutes, and when the service shuts down. As a backstop, every sandbox terminates itself two hours after it starts.

To find and stop sandboxes left over from a crash, use the [Render CLI](https://render.com/docs/cli) (version 2.32.0 or later):

```bash
render sandboxes list
render sandboxes stop sbx-... --confirm
```

To remove the service, delete it in the Dashboard.

## Troubleshooting

| Symptom | Likely cause | What to check |
| --- | --- | --- |
| Upload returns `503` "The sandbox failed to start" | Sandboxes aren't enabled for the workspace, or `RENDER_API_KEY` or `RENDER_WORKSPACE_ID` is wrong | The service logs show the Render API error. Confirm **Sandbox Group** appears under **+ New**. |
| Every request returns `503` "Set API_TOKEN" | `API_TOKEN` is empty | The service's **Environment** page |
| The stream ends with an `error` event | Usually an Anthropic API error: a bad key, an unknown `ANTHROPIC_MODEL`, or a rate limit | The service logs show the full exception. |
| Sessions return `404` after a deploy | Sessions live in memory, so a deploy or restart ends them | Create a new session. See [current limitations](#current-limitations). |
| The answer says a package isn't installed | Only pandas, numpy, and matplotlib are installed | [Add packages](1_EXTENSION.md#add-python-packages) |

## Current limitations

- Sessions live in the web service's memory. A deploy, restart, or crash ends every session, and the service must run as a single instance. [Persist sessions](1_EXTENSION.md#persist-sessions) explains how to lift this.
- Each `run_python` call is a new process, so Python variables don't carry over between calls. Files in `/workspace` do.
- Only CSV uploads are accepted.
- There's no per-user isolation: everyone with `API_TOKEN` is the same caller. Put the service behind your own authentication before exposing it to users.
