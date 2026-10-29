# Takeaways

The patterns in this template that are worth reusing in your own agents.

## Architecture

- **Run the loop outside the sandbox.** With the sandbox as a tool, every credential stays in your service, and the sandbox holds only the data and code the agent works on. This is the default shape for product agents that need to run code.
- **Give each session its own sandbox.** No state leaks between users or conversations, and a session's files and installed packages carry over from one question to the next.
- **Let idle sandboxes suspend.** Set `idle_timeout_seconds` so a sandbox suspends between questions instead of billing while it waits for a person to type. The next command wakes it with its files intact.
- **Start slow work early.** The sandbox starts when the session is created, so it's usually ready by the time the first file is uploaded.
- **One tool can be enough.** A model that can run Python can inspect, compute, chart, and check its own work. Add tools for what the sandbox must not do, such as calls that need credentials.

## Security

- **Put nothing secret in the sandbox.** Anything in a sandbox can be read by the code running there. If the sandbox doesn't need a key, don't give it one.
- **Default to an egress allow-list.** List exactly the hosts the workload needs. Prebuild the environment to get to `deny-all`.
- **Treat sandbox output as untrusted data.** Validate file names and sizes before you download, and never execute what comes back.
- **Bound everything the model controls.** Cap tool rounds, script runtime, output size sent back to the model, file sizes, and concurrent sessions.

## Reliability

- **Clean up at every level, and keep a backstop.** Delete, idle reaping, and shutdown handle the normal cases. A sandbox lifetime (`timeout_seconds`) covers the crash that skips all three.
- **Commit conversation history only when a turn succeeds.** A half-finished tool exchange makes every later model request fail. Working on a copy keeps the session usable after any error.
- **Run each script as a fresh process with a timeout.** A crash or infinite loop costs one tool call, not the session.
- **Tell the model about its environment.** The prompt says where files are, that variables don't persist between scripts, where to save charts, and that there's no internet. Most agent failures in a sandbox come from wrong assumptions about the machine.

## Python on Render

- **Python agents run as ordinary web services.** FastAPI, the Anthropic SDK, and the Render SDK are all async, so one instance streams many sessions at once.
- **`uv` works natively.** With a `uv.lock` in the repository, Render installs `uv` automatically. The build is `uv sync --frozen`.
