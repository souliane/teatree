"""Local Git and a real executable in place of the external Playwright process."""

import json
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import override

from django.core.management import call_command

from teatree.core.e2e_scenario import EMPTY_EXTRAS_CONTEXT, E2eExtrasContext
from teatree.core.management.commands import e2e as command
from teatree.seam_default.overlay import DefaultOverlay
from teatree.utils.env import scoped_environ
from tests._git_repo import make_git_repo, run_git

SPEC = "specs/example/cart.spec.ts"
PREVIOUS_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01"
    b"\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDA"
    b"Tx\x9cc```\x00\x00\x00\x04\x00\x01\xf6\x178U\x00\x00\x00"
    b"\x00IEND\xaeB`\x82"
)

# An actual child process writes the same convention as CLIENT's artifacts.ts. It
# deliberately writes no screencast frames, so trace extraction cannot save the test.
PLAYWRIGHT = r"""
import hashlib
import json
import os
from pathlib import Path
import struct
import sys
import time
import zipfile
import zlib

def png(seed):
    rgb = hashlib.sha256(seed.encode()).digest()[:3]
    def chunk(kind, data):
        return struct.pack('!I', len(data)) + kind + data + struct.pack('!I', zlib.crc32(kind + data))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('!2I5B', 1, 1, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(b'\x00' + rgb)) + chunk(b'IEND', b''))

label = os.environ['CAPTURE_TEST_LABEL']
image_seed = os.environ.get('CAPTURE_TEST_IMAGE_SEED') or label
shots = {
    'contrib': Path('contrib/artifacts/12345'),
    'root-env': Path('artifacts/12345') / os.environ['T3_E2E_TARGET'],
}[os.environ['CAPTURE_TEST_CONVENTION']]
observation = Path(os.environ['CAPTURE_TEST_OBSERVATION'])
observation.write_text(json.dumps({
    'spec': sys.argv[3], 'target': os.environ['T3_E2E_TARGET'],
    'tenant': os.environ['E2E_TENANT'], 'cwd': str(Path.cwd()),
    'artifacts_dir': os.environ.get('T3_E2E_ARTIFACTS_DIR', ''), 'shots': str(shots.resolve()),
}), encoding='utf-8')
pause = os.environ.get('CAPTURE_TEST_PAUSE')
if pause:
    gate = Path(pause)
    (gate / 'started').touch()
    deadline = time.monotonic() + 15
    while not (gate / 'release').exists():
        if time.monotonic() > deadline:
            raise SystemExit(99)
        time.sleep(0.01)
shots.mkdir(parents=True, exist_ok=True)
for name in ('status', 'list'):
    (shots / f'{name}.png').write_bytes(png(image_seed + name))
(shots / 'state.json').write_text('{"cookies": ["private-fixture"]}', encoding='utf-8')
results = Path('test-results/cart-chromium')
results.mkdir(parents=True, exist_ok=True)
with zipfile.ZipFile(results / 'trace.zip', 'w') as archive:
    archive.writestr('0-trace.trace', '{"type":"before","callId":"private-fixture"}\n')
(results / 'state.json').write_text('{"cookies": ["private-fixture"]}', encoding='utf-8')
code = int(os.environ['CAPTURE_TEST_RC'])
if counts := os.environ.get('T3_PLAYWRIGHT_COUNTS_FILE'):
    Path(counts).write_text(json.dumps({'failed' if code else 'passed': 1}), encoding='utf-8')
raise SystemExit(code)
"""


class OfflineOverlay(DefaultOverlay):
    """Only external setup differs; capture collection is the built-in overlay's own."""

    def __init__(self, upstream: Path) -> None:
        super().__init__()
        self.upstream = upstream

    @override
    def get_e2e_config(self) -> dict[str, str]:
        return {
            "runner": "external",
            "url": self.upstream.as_uri(),
            "ref": "main",
            "project_path": "fixture/specs",
            "e2e_dir": "e2e",
        }

    @override
    def env_extras(
        self, env_cache: dict[str, str], *, context: E2eExtrasContext = EMPTY_EXTRAS_CONTEXT
    ) -> dict[str, str]:
        # Authentication is outside this regression. The request supplies the
        # tenant and base URL; no real secret store or service is consulted.
        return {"E2E_CAPTURE_EVIDENCE": "1"}

    @override
    def e2e_preflight(
        self, *, customer: str | None = None, base_url: str | None = None, specs_path: Path | None = None
    ) -> list[Callable[[], None]]:
        return []


@dataclass(frozen=True)
class Run:
    code: int
    output: str
    observation_path: Path

    @property
    def observation(self) -> dict[str, str]:
        return json.loads(self.observation_path.read_text(encoding="utf-8"))


@dataclass(frozen=True)
class Invocation:
    ref: str = "main"
    target: str = "dev"
    tenant: str = "sample-a"
    code: int = 0
    pause: Path | None = None
    image_seed: str = ""
    convention: str = "contrib"
    explicit_artifacts: bool = True


DEFAULT_INVOCATION = Invocation()


@dataclass(frozen=True)
class CaptureCommand:
    root: Path
    upstream: Path
    executable_dir: Path

    def run(self, label: str, options: Invocation = DEFAULT_INVOCATION) -> Run:
        observation = self.root / f"{label}.observed.json"
        variables = {
            "T3_OVERLAY_NAME": "example",
            "E2E_TENANT": options.tenant,
            "BASE_URL": "https://example.invalid",
            "PATH": f"{self.executable_dir}{os.pathsep}{os.environ['PATH']}",
            "CAPTURE_TEST_LABEL": label,
            "CAPTURE_TEST_RC": str(options.code),
            "CAPTURE_TEST_IMAGE_SEED": options.image_seed,
            "CAPTURE_TEST_CONVENTION": options.convention,
            "CAPTURE_TEST_OBSERVATION": str(observation),
        }
        if options.pause is not None:
            variables["CAPTURE_TEST_PAUSE"] = str(options.pause)
        out, err = StringIO(), StringIO()
        actual_code = 0
        with scoped_environ(variables, directory=self.root):
            try:
                artifact_options = (
                    {"artifacts_dir": str(self.root / "shared-output")} if options.explicit_artifacts else {}
                )
                call_command(
                    command.Command(),
                    "external",
                    test_path=SPEC,
                    target=options.target,
                    branch=options.ref,
                    stdout=out,
                    stderr=err,
                    **artifact_options,
                )
            except SystemExit as exc:
                actual_code = int(exc.code)
        return Run(actual_code, out.getvalue() + err.getvalue(), observation)


def make_command(root: Path) -> CaptureCommand:
    upstream = make_git_repo(root / "upstream")
    suite = upstream / "e2e"
    (suite / SPEC).parent.mkdir(parents=True)
    (suite / SPEC).write_text("// Local executable fixture; no browser is started.\n", encoding="utf-8")
    capture_roots = [
        suite / "contrib/artifacts/12345",
        suite / "artifacts/12345/dev",
        suite / "artifacts/12345/qa",
    ]
    for shots in capture_roots:
        shots.mkdir(parents=True)
        (shots / "stale.png").write_bytes(PREVIOUS_PNG)
        (shots / "status.png").write_bytes(PREVIOUS_PNG)
    run_git(upstream, "add", ".")
    run_git(upstream, "commit", "-qm", "spec and prior captures")
    run_git(upstream, "branch", "other")
    executable_dir = root / "bin"
    executable_dir.mkdir()
    executable = executable_dir / "npx"
    executable.write_text(f"#!{sys.executable}\n{PLAYWRIGHT}", encoding="utf-8")
    executable.chmod(0o755)
    return CaptureCommand(root, upstream, executable_dir)
