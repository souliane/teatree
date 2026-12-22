"""The e2e image ships the browsers of exactly the Playwright the compose lane installs.

The compose ``e2e`` service mounts this tree and runs ``uv run`` against its own
``uv.lock``, so the Python ``playwright`` it imports is the locked one. That package
looks for the browser build of its OWN release; an image built for another release
has none, and every browser test dies with "Executable doesn't exist".
"""
# test-path: cross-cutting — pins a Dockerfile to a lockfile; neither is a teatree module.

import os
import re
import subprocess
import tomllib
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_IMAGE_TAG = re.compile(r"^FROM mcr\.microsoft\.com/playwright/python:v(\d+\.\d+\.\d+)-", re.MULTILINE)


def _image_playwright_version() -> str:
    match = _IMAGE_TAG.search((_ROOT / "dev" / "Dockerfile.e2e").read_text(encoding="utf-8"))
    assert match, "dev/Dockerfile.e2e no longer builds FROM a playwright/python:v<X.Y.Z>-* image"
    return match.group(1)


def _locked_playwright_version() -> str:
    lock = tomllib.loads((_ROOT / "uv.lock").read_text(encoding="utf-8"))
    versions = [package["version"] for package in lock["package"] if package["name"] == "playwright"]
    assert len(versions) == 1, f"uv.lock resolves playwright {len(versions)} times: {versions}"
    return versions[0]


def test_the_e2e_image_matches_the_locked_playwright() -> None:
    assert _image_playwright_version() == _locked_playwright_version()


def _install_browser_uv(tmp_path: Path, *, download_status: int = 0) -> int:
    dockerfile = (_ROOT / "dev" / "Dockerfile.e2e").read_text().replace(chr(92) + "\n", " ")
    (step,) = (line for line in dockerfile.splitlines() if line.startswith("RUN ") and "astral.sh/uv" in line)
    command = re.sub(r"^RUN (?:--mount=\S+ +)?", "", step)
    curl = tmp_path / "curl"
    curl.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$@" > request\n'
        'if [ "$DOWNLOAD_STATUS" != 0 ]; then exit "$DOWNLOAD_STATUS"; fi\n'
        'printf "touch installed\\n"\n'
    )
    curl.chmod(0o755)
    environment = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "DOWNLOAD_STATUS": str(download_status),
    }
    return subprocess.run(["/bin/sh", "-c", command], cwd=tmp_path, env=environment, check=False).returncode


def test_browser_image_fetches_the_release_selected_by_the_ci_image(tmp_path: Path) -> None:
    (tmp_path / "Dockerfile.test").write_text("ARG UV_VERSION=9.8.7\n")

    assert _install_browser_uv(tmp_path) == 0
    assert "https://astral.sh/uv/9.8.7/install.sh" in (tmp_path / "request").read_text().splitlines()
    assert (tmp_path / "installed").exists()


def test_browser_image_refuses_a_failed_installer_download(tmp_path: Path) -> None:
    (tmp_path / "Dockerfile.test").write_text("ARG UV_VERSION=9.8.7\n")

    assert _install_browser_uv(tmp_path, download_status=22) != 0
    assert not (tmp_path / "installed").exists()


def test_browser_image_requires_a_numeric_ci_pin_before_fetching(tmp_path: Path) -> None:
    (tmp_path / "Dockerfile.test").write_text("ARG UV_VERSION=latest\n")

    assert _install_browser_uv(tmp_path) != 0
    assert not (tmp_path / "request").exists()
