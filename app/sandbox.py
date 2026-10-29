import asyncio
import base64
import logging
import re
import shlex
from dataclasses import dataclass
from pathlib import Path

from render import RenderAsync
from render.sandbox import EgressRule, NetworkPolicy, SandboxExecExit, SandboxExecOutput

from app import config

log = logging.getLogger(__name__)

DATA_DIR = "/workspace/data"
OUTPUT_DIR = "/workspace/output"
CELLS_DIR = "/workspace/.cells"
VENV = "/opt/analyst"
PYTHON = f"{VENV}/bin/python"

# The sandbox needs the package index during setup and nothing else.
# The model and the Render API are called from the web service, not from here.
EGRESS = NetworkPolicy(
    type="allow-list",
    rules=[EgressRule(domain="pypi.org"), EgressRule(domain="files.pythonhosted.org")],
)

SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
TIMEOUT_EXIT_CODES = {124, 137}


@dataclass
class ExecResult:
    exit_code: int | None
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.exit_code == 0

    @property
    def timed_out(self) -> bool:
        return self.exit_code in TIMEOUT_EXIT_CODES


@dataclass
class OutputFile:
    name: str
    size: int


class AnalysisSandbox:
    """One Render Sandbox with a Python data stack, owned by one chat session."""

    def __init__(self, client: RenderAsync, sandbox_id: str):
        self._sandboxes = client.sandboxes
        self.id = sandbox_id
        self._cells = 0

    @classmethod
    async def create(cls, client: RenderAsync) -> "AnalysisSandbox":
        sandbox = await client.sandboxes.create(
            timeout_seconds=config.SANDBOX_LIFETIME_SECONDS,
            idle_timeout_seconds=config.SANDBOX_IDLE_SUSPEND_SECONDS,
            network_policy=EGRESS,
            env={"MPLBACKEND": "Agg"},
        )
        log.info("created sandbox %s", sandbox.id)
        analysis = cls(client, sandbox.id)
        try:
            await client.sandboxes.wait_until_running(
                sandbox.id, timeout_seconds=config.SANDBOX_START_SECONDS
            )
            await analysis._install_packages()
        except BaseException:
            await analysis.terminate()
            raise
        return analysis

    async def _install_packages(self) -> None:
        packages = " ".join(shlex.quote(p) for p in config.SANDBOX_PACKAGES)
        result = await self.exec(
            f"python3 -m venv {VENV} && "
            f"{VENV}/bin/pip install --quiet --disable-pip-version-check {packages} && "
            f"mkdir -p {DATA_DIR} {OUTPUT_DIR} {CELLS_DIR}"
        )
        if not result.ok:
            raise RuntimeError(f"Sandbox setup failed: {result.stderr[-2000:]}")

    async def exec(self, command: str) -> ExecResult:
        stdout, stderr, exit_code = [], [], None
        async for event in self._sandboxes.exec(self.id, command):
            if isinstance(event, SandboxExecOutput):
                (stderr if event.stream == "stderr" else stdout).append(event.data)
            elif isinstance(event, SandboxExecExit):
                exit_code = event.exit_code
        return ExecResult(exit_code, "".join(stdout), "".join(stderr))

    async def run_python(self, code: str) -> ExecResult:
        self._cells += 1
        cell = f"{CELLS_DIR}/cell_{self._cells}.py"
        encoded = base64.b64encode(code.encode()).decode()
        timeout = config.CODE_TIMEOUT_SECONDS
        return await self.exec(
            f"printf %s '{encoded}' | base64 -d > {cell} && "
            f"cd /workspace && timeout -k 5 {timeout} {PYTHON} {cell}"
        )

    async def upload(self, local_path: Path, name: str) -> str:
        if not SAFE_NAME.match(name):
            raise ValueError(f"Unsafe file name: {name!r}")
        remote = f"{DATA_DIR}/{name}"
        await self._sandboxes.copy_to(self.id, local_path, remote)
        return remote

    async def list_outputs(self) -> list[OutputFile]:
        result = await self.exec(
            f"find {OUTPUT_DIR} -maxdepth 1 -type f -printf '%f\\t%s\\n'"
        )
        files = []
        for line in result.stdout.splitlines():
            name, _, size = line.partition("\t")
            if SAFE_NAME.match(name) and size.isdigit():
                files.append(OutputFile(name, int(size)))
        return files

    async def download_output(self, name: str, destination: Path) -> Path:
        if not SAFE_NAME.match(name):
            raise ValueError(f"Unsafe file name: {name!r}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        await self._sandboxes.copy_from(self.id, f"{OUTPUT_DIR}/{name}", destination)
        return destination

    async def terminate(self) -> None:
        try:
            await asyncio.wait_for(self._sandboxes.terminate(self.id), timeout=15)
            log.info("terminated sandbox %s", self.id)
        except Exception:
            log.exception(
                "could not confirm termination of sandbox %s; it stops on its own "
                "after its lifetime, or run: render sandboxes stop %s --confirm",
                self.id,
                self.id,
            )
