"""The frontend the pipeline built at a checkout's head, fetched in a run pod and unpacked to be served.

A run pod holds no forge login, so the pipelines at the head, their jobs and the build job's artifact are read through
the worker's forge read. The instance's skill names the build job and the folder of the built app in its artifact.

    python -m teatree.agent_sandbox.head_build <checkout> --project <namespace/project> --job <build job> \
        --dir <built app folder in the artifact> --out <empty folder>

It prints the folder holding the build's ``index.html``. Exit 3: no pipeline at the head has a successful build job.
"""

import argparse
import json
import subprocess  # noqa: S404 — the forge read goes through the run's own t3 shim
import sys
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Final, Protocol
from urllib.parse import quote

from teatree.merge_gates.ci_head_pipeline import Job, read_jobs
from teatree.utils.run import CommandFailedError, run_checked

EX_NO_BUILD: Final = 3
WHY: Final = "the build of the checkout head an end-to-end run serves"
SHIM: Final = (sys.executable, "-m", "teatree.agent_sandbox.t3_shim", "teatree", "forge_read")
READ_SECONDS: Final = 300


class HeadBuildError(RuntimeError):
    """The head's build cannot be fetched or is no built app."""


class NoHeadBuildError(HeadBuildError):
    """No pipeline at the head has a successful build job."""


class ForgeReader(Protocol):
    def json(self, path: str) -> bytes: ...

    def raw(self, path: str) -> bytes: ...


@dataclass(frozen=True, slots=True)
class BridgedRead:
    """The worker's forge read, asked from *checkout* so the bridge knows the run."""

    checkout: Path

    def json(self, path: str) -> bytes:
        return self._read(path)

    def raw(self, path: str) -> bytes:
        return self._read(path, "--raw")

    def _read(self, path: str, *flags: str) -> bytes:
        argv = [*SHIM, path, "--why", WHY, *flags]
        try:
            done = subprocess.run(argv, cwd=self.checkout, capture_output=True, timeout=READ_SECONDS, check=False)  # noqa: S603 — no shell
        except (OSError, subprocess.TimeoutExpired) as exc:
            msg = f"the worker's forge read of {path} did not answer: {exc}"
            raise HeadBuildError(msg) from exc
        if done.returncode != 0:
            msg = f"the worker's forge read of {path} failed: {done.stderr.decode(errors='replace').strip()}"
            raise HeadBuildError(msg)
        return done.stdout


@dataclass(frozen=True, slots=True)
class HeadBuild:
    """Where the instance's pipeline keeps a built app: the project, the build job, its folder in the artifact."""

    project: str
    job: str
    build_dir: str

    def job_at(self, read: ForgeReader, head: str) -> Job:
        """The successful build job of a pipeline that ran at *head*, a branch or a merge request pipeline."""
        client = _Pipelines(read)
        for pipeline in client.get_json_paginated(f"projects/{quote(self.project, safe='')}/pipelines?sha={head}"):
            for job in read_jobs(client, self.project, int(str(pipeline["id"]))):
                if job.name == self.job and job.status == "success":
                    return job
        msg = f"no pipeline at {head[:12]}, the checkout head, has a successful {self.job}"
        raise NoHeadBuildError(msg)

    def unpack(self, archive: bytes, out: Path) -> Path:
        try:
            zipfile.ZipFile(BytesIO(archive)).extractall(out)
        except zipfile.BadZipFile as exc:
            msg = f"the artifact of {self.job} is not a zip archive"
            raise HeadBuildError(msg) from exc
        built = out / self.build_dir
        if not (built / "index.html").is_file():
            msg = f"the artifact of {self.job} holds no {self.build_dir}/index.html, so it is not the built app"
            raise HeadBuildError(msg)
        return built

    def fetch(self, checkout: Path, out: Path, read: ForgeReader) -> Path:
        """The folder of the app the pipeline built at *checkout*'s head, unpacked under *out*."""
        job = self.job_at(read, head_of(checkout))
        return self.unpack(read.raw(f"projects/{quote(self.project, safe='')}/jobs/{job.id}/artifacts"), out)


class _Pipelines:
    def __init__(self, read: ForgeReader) -> None:
        self._read = read

    def get_json_paginated(self, endpoint: str, *, require_list: bool = False) -> Sequence[Mapping[str, object]]:
        rows = json.loads(self._read.json(endpoint))
        if require_list and not isinstance(rows, list):
            msg = f"the forge answered {endpoint} with no list"
            raise HeadBuildError(msg)
        return rows if isinstance(rows, list) else []


def head_of(checkout: Path) -> str:
    try:
        return run_checked(["git", "rev-parse", "HEAD"], cwd=checkout).stdout.strip()
    except (CommandFailedError, OSError) as exc:
        msg = f"the head of {checkout} could not be read: {exc}"
        raise HeadBuildError(msg) from exc


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("checkout", type=Path)
    parser.add_argument("--project", required=True, help="the checkout's forge project, namespace/project")
    parser.add_argument("--job", required=True, help="the name of the job that builds the app")
    parser.add_argument("--dir", required=True, help="the folder of the built app inside that job's artifact")
    parser.add_argument("--out", required=True, type=Path, help="an empty folder to unpack the artifact into")
    options = parser.parse_args(argv)
    build = HeadBuild(options.project, options.job, options.dir)
    try:
        built = build.fetch(options.checkout, options.out, BridgedRead(options.checkout))
    except NoHeadBuildError as exc:
        sys.stderr.write(f"{exc}\n")
        return EX_NO_BUILD
    except HeadBuildError as exc:
        sys.stderr.write(f"{exc}\n")
        return 1
    sys.stdout.write(f"{built}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
