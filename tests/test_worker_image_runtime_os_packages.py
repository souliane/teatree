"""Every image a worker role runs a managed repo's HOST lane in declares its runtime OS packages.

The host lane runs ``manage.py`` / ``pytest`` in the worker's own interpreter, so a
managed Django repo's native dependencies have to be IN the image: without them, an
import raises during ``django.setup()`` and aborts pytest COLLECTION for the whole repo.

The assertion is on the image DECLARATION, never on a running container — an
agent that ``apt-get install``s the packages into a live worker satisfies a
container probe and loses them on the next restart.
"""

import re
from pathlib import Path

import pytest

from teatree.deploy_layout import BASE_DOCKERFILE

REPO_ROOT = Path(__file__).resolve().parents[1]

WORKER_DOCKERFILES = (REPO_ROOT / BASE_DOCKERFILE,)

_RUNTIME_OS_PACKAGES_ARG = re.compile(
    r'^ARG\s+FACTORY_RUNTIME_OS_PACKAGES="([^"]*)"',
    re.MULTILINE,
)


def _declared_packages(dockerfile: Path) -> set[str]:
    content = dockerfile.read_text(encoding="utf-8")
    match = _RUNTIME_OS_PACKAGES_ARG.search(content)
    assert match, (
        f"{dockerfile.relative_to(REPO_ROOT)} declares no "
        f'ARG FACTORY_RUNTIME_OS_PACKAGES="..." — a worker role running the host '
        f"lane there cannot import the managed repo"
    )
    return set(match.group(1).split())


@pytest.mark.parametrize("dockerfile", WORKER_DOCKERFILES, ids=lambda p: p.name)
def test_declared_packages_are_actually_installed(dockerfile: Path) -> None:
    """A declaration no ``apt-get install`` consumes is inert — the image still lacks them."""
    content = dockerfile.read_text(encoding="utf-8")
    installs = [line for line in content.splitlines() if "${FACTORY_RUNTIME_OS_PACKAGES}" in line]
    assert any("apt-get install" in line for line in installs), (
        f"{dockerfile.relative_to(REPO_ROOT)} declares FACTORY_RUNTIME_OS_PACKAGES but never apt-installs it"
    )
