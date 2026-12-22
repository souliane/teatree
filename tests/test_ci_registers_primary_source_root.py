"""Local Docker runs that mount the checkout into Docker register it as the primary source root.

Resolving the canonical control DB is refused for any source root that is not the registered primary
(``FACTORY_CLONE_DIR``) or a sealed generation tree. The jobs that run in Docker see the same
checkout at ``/app`` (a bind mount), not at the host's workspace path, and a container does not inherit
the host's environment: each ``docker run`` that mounts the checkout registers ``/app`` itself, in the
local scripts that mirror those jobs.
"""

import re
from pathlib import Path

import pytest
import yaml

from teatree.deploy_layout import LOCAL_DEVELOPMENT_COMPOSE

_ROOT = Path(__file__).resolve().parents[1]
_DOCKER_RUN = re.compile(r"docker run\b[^\n]*")
_CHECKOUT_MOUNT = '"$PWD":/app'
_CONTAINER_REGISTRATION = "FACTORY_CLONE_DIR=/app"
_LOCAL_SCRIPTS = ("dev/test-matrix.sh",)


def _checkout_mounting_docker_runs(script: str) -> list[str]:
    """Every ``docker run`` command in *script* that bind-mounts the checkout, continuations joined."""
    joined = re.sub(r"\\\n\s*", " ", script)
    return [match.group(0) for match in _DOCKER_RUN.finditer(joined) if _CHECKOUT_MOUNT in match.group(0)]


@pytest.mark.parametrize("script", _LOCAL_SCRIPTS)
def test_the_local_ci_mirror_registers_the_mounted_checkout_as_the_primary_source_root(script: str) -> None:
    commands = _checkout_mounting_docker_runs((_ROOT / script).read_text(encoding="utf-8"))

    assert commands
    assert [command for command in commands if _CONTAINER_REGISTRATION not in command] == []


def test_every_compose_checkout_has_an_isolated_or_registered_source_root() -> None:
    compose = _ROOT / LOCAL_DEVELOPMENT_COMPOSE
    services = yaml.safe_load(compose.read_text(encoding="utf-8"))["services"]
    mounted = set()
    for name, service in services.items():
        for volume in service.get("volumes", []):
            if isinstance(volume, str):
                source, _, target = volume.partition(":")
                target = target.partition(":")[0]
            else:
                source, target = volume.get("source", ""), volume.get("target", "")
            if not source or (compose.parent / source).resolve() != _ROOT.resolve():
                continue
            mounted.add(name)
            env = service.get("environment", {})
            if isinstance(env, list):
                env = dict(item.partition("=")[::2] for item in env)
            private = Path(env.get("XDG_DATA_HOME") or "")
            if private.is_absolute() and not private.is_relative_to(target):
                continue
            assert env.get("FACTORY_CLONE_DIR") == target == service.get("working_dir"), name
    assert mounted
