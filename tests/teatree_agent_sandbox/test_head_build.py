"""A run pod fetches the frontend CI built at its checkout's head, or says there is none so the run builds it."""

import io
import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from teatree.agent_sandbox import head_build
from teatree.agent_sandbox.head_build import EX_NO_BUILD, BridgedRead, HeadBuild, HeadBuildError, NoHeadBuildError

PROJECT = "example-group/example-client"
ENCODED = "example-group%2Fexample-client"
JOB = "build:app"
BUILD_DIR = "dist/apps/web"
GIT = shutil.which("git") or "/usr/bin/git"
BUILD = HeadBuild(PROJECT, JOB, BUILD_DIR)


def _checkout(root: Path) -> tuple[Path, str]:
    checkout = root / "checkout"
    checkout.mkdir()
    subprocess.run([GIT, "init", "-q", "-b", "feature", str(checkout)], check=True)
    (checkout / "a.ts").write_text("change\n")
    subprocess.run([GIT, "-C", str(checkout), "add", "."], check=True)
    subprocess.run(
        [GIT, "-C", str(checkout), "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "x"],
        check=True,
    )
    head = subprocess.run(
        [GIT, "-C", str(checkout), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    return checkout, head


def _zip(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, text in files.items():
            archive.writestr(zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0)), text)
    return buffer.getvalue()


class FakeWorkerRead:
    """The worker's forge read: two pipelines at the head, the second with the successful build."""

    def __init__(self, head: str, *, build_status: str = "success", archive: bytes | None = None) -> None:
        self.head, self.build_status, self.asked = head, build_status, list[tuple[str, bool]]()
        self.archive = archive if archive is not None else _zip({f"{BUILD_DIR}/index.html": "<html>", "x.js": ""})

    def raw(self, path: str) -> bytes:
        self.asked.append((path, True))
        assert path == f"projects/{ENCODED}/jobs/92/artifacts"
        return self.archive

    def json(self, path: str) -> bytes:
        self.asked.append((path, False))
        answers: dict[str, object] = {
            f"projects/{ENCODED}/pipelines?sha={self.head}": [{"id": 11}, {"id": 12}],
            f"projects/{ENCODED}/pipelines/11/jobs?per_page=100": [{"id": 90, "name": JOB, "status": "failed"}],
            f"projects/{ENCODED}/pipelines/12/jobs?per_page=100": [
                {"id": 91, "name": "test:unit", "status": "success"},
                {"id": 92, "name": JOB, "status": self.build_status},
            ],
        }
        return json.dumps(answers[path]).encode()


class TestTheHeadBuild:
    def test_the_successful_build_at_the_head_is_unpacked_and_its_app_folder_named(self, tmp_path: Path) -> None:
        checkout, head = _checkout(tmp_path)
        read = FakeWorkerRead(head)

        built = BUILD.fetch(checkout, tmp_path / "out", read)

        assert built == tmp_path / "out" / BUILD_DIR
        assert (built / "index.html").read_text() == "<html>"
        assert (f"projects/{ENCODED}/jobs/92/artifacts", True) in read.asked

    def test_a_head_without_a_successful_build_says_so_for_the_fallback(self, tmp_path: Path) -> None:
        checkout, head = _checkout(tmp_path)

        with pytest.raises(NoHeadBuildError, match=f"successful {JOB}"):
            BUILD.fetch(checkout, tmp_path / "out", FakeWorkerRead(head, build_status="failed"))

    @pytest.mark.parametrize(
        ("archive", "problem"),
        [(b"not a zip", "not a zip archive"), (_zip({"other/index.html": ""}), f"no {BUILD_DIR}/index.html")],
    )
    def test_an_artifact_that_is_not_the_built_app_is_refused(
        self, tmp_path: Path, archive: bytes, problem: str
    ) -> None:
        checkout, head = _checkout(tmp_path)

        with pytest.raises(HeadBuildError, match=problem) as raised:
            BUILD.fetch(checkout, tmp_path / "out", FakeWorkerRead(head, archive=archive))

        assert not isinstance(raised.value, NoHeadBuildError)


class TestTheCommand:
    def _main(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read: FakeWorkerRead, checkout: Path) -> int:
        monkeypatch.setattr(head_build, "BridgedRead", lambda _checkout: read)
        argv = [str(checkout), "--project", PROJECT, "--job", JOB, "--dir", BUILD_DIR, "--out", str(tmp_path / "o")]
        return head_build.main(argv)

    def test_it_prints_the_app_folder(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        checkout, head = _checkout(tmp_path)

        assert self._main(tmp_path, monkeypatch, FakeWorkerRead(head), checkout) == 0
        assert capsys.readouterr().out.strip() == str(tmp_path / "o" / BUILD_DIR)

    def test_no_build_at_the_head_exits_with_its_own_status(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        checkout, head = _checkout(tmp_path)

        assert self._main(tmp_path, monkeypatch, FakeWorkerRead(head, build_status="failed"), checkout) == EX_NO_BUILD
        assert JOB in capsys.readouterr().err


class TestTheBridgedRead:
    def test_it_asks_the_runs_forge_read_from_the_checkout_and_returns_its_bytes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        echo = "import json, os, sys; sys.stdout.write(json.dumps([os.getcwd(), sys.argv[1:]]))"
        monkeypatch.setattr(head_build, "SHIM", (sys.executable, "-c", echo))

        answer = BridgedRead(tmp_path).raw("projects/x/jobs/1/artifacts")

        cwd, argv = json.loads(answer)
        assert Path(cwd).resolve() == tmp_path.resolve()
        assert argv == ["projects/x/jobs/1/artifacts", "--why", head_build.WHY, "--raw"]

    def test_a_refused_read_names_the_path_and_the_refusal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        refuse = "import sys; sys.stderr.write('forge read failed: HTTP 403'); sys.exit(1)"
        monkeypatch.setattr(head_build, "SHIM", (sys.executable, "-c", refuse))

        with pytest.raises(HeadBuildError, match="projects/x/pipelines failed: forge read failed: HTTP 403"):
            BridgedRead(tmp_path).json("projects/x/pipelines")
