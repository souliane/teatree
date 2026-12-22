"""Shared fixtures for the hook-gate tests."""

from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from teatree.hooks import _repo_visibility, _ssh_alias, repo_visibility_cli
from tests.teatree_hooks._declared_private import DECLARED, answering


@pytest.fixture
def ssh_alias_resolver(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[str, str], None]]:
    calls: list[str] = []
    configured_alias: str | None = None

    def configure(alias: str, hostname: str) -> None:
        nonlocal configured_alias
        configured_alias = alias

        def resolve(argv: Sequence[str], *, timeout: float, expected_codes: object) -> CompletedProcess[str]:
            calls.append(argv[-1])
            assert argv[-3:] == ["-G", "--", alias]
            assert timeout == 2
            assert expected_codes is None
            config = Path.home() / ".ssh" / "config"
            assert f'Include "{config}"' in Path(argv[2]).read_text(encoding="utf-8")
            assert f"Host {alias}\n  HostName {hostname}" in config.read_text(encoding="utf-8")
            return CompletedProcess(argv, 0, f"hostname {hostname}\n", "")

        monkeypatch.setattr(_ssh_alias, "run_bounded_group", resolve)

    yield configure
    assert configured_alias in calls


@pytest.fixture(autouse=True)
def _declared_private_probe(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    DECLARED.clear()
    for module in (_repo_visibility, repo_visibility_cli):
        monkeypatch.setattr(module, "slug_visibility", answering(module.slug_visibility))
    yield
    DECLARED.clear()
