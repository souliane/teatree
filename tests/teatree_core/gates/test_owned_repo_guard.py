"""Unknown-repo SCOPE gate (`owned_repo_guard`): opt-in, fail-CLOSED on unknown.

The gate holds an out-of-scope push/merge for the operator. It is opt-in
(``require_owned_repo_approval``), misconfig-guarded (empty ``owned_repos``
passes), satisfiable per-invocation (``approved``), and fails CLOSED on a
clean ``unknown`` verdict — the OPPOSITE polarity to the visibility gate.
"""

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from teatree.core import overlay_loader
from teatree.core.gates.owned_repo_guard import PushScopeVerdict, classify_active_push, merge_clear_refusal
from teatree.core.overlay import OverlayBase, OverlayConfig
from teatree.utils.throttled_log import reset_throttle

if TYPE_CHECKING:
    from teatree.core.models.worktree import Worktree
    from teatree.core.overlay import ProvisionStep

_RESOLVER_ERROR_MSG = "overlay registry wedged"


class _Overlay(OverlayBase):
    def __init__(self, *, owned: dict[str, list[str]], flag: bool) -> None:
        self.config = OverlayConfig()
        self.config.owned_repos = dict(owned)
        self.config.require_owned_repo_approval = flag

    def get_repos(self) -> list[str]:
        return []

    def get_provision_steps(self, worktree: "Worktree") -> list["ProvisionStep"]:
        _ = worktree
        return []


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],  # noqa: S607
        cwd=cwd,
        check=True,
        capture_output=True,
        env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"},
    )


def _repo(path: Path, remote_url: str) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-b", "main")
    _git(path, "remote", "add", "origin", remote_url)
    return path


_TEATREE = {"github.com": ["souliane"]}


class TestScopeGateFailsOpenButWarns:
    """F2.5: a resolver EXCEPTION keeps the gate fail-OPEN but now WARNS (throttled).

    A broken overlay registry must never wedge a push / merge (never-lockout), but
    the prior code swallowed the exception with ZERO logging — a permanently broken
    resolver disabled the scope gate silently forever. The fix keeps fail-open and
    surfaces the fault at a throttled warning.
    """

    def test_classify_active_push_warns_and_allows_on_resolver_error(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        reset_throttle()

        def _boom() -> dict[str, object]:
            raise RuntimeError(_RESOLVER_ERROR_MSG)

        monkeypatch.setattr(overlay_loader, "get_all_overlays", _boom)
        with caplog.at_level("WARNING"):
            verdict = classify_active_push("github.com/randomuser/randomrepo")
        assert verdict is PushScopeVerdict.ALLOW
        assert any("scope gate" in rec.message and "failing OPEN" in rec.message for rec in caplog.records)

    def test_merge_clear_refusal_warns_and_proceeds_on_resolver_error(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        reset_throttle()

        def _boom() -> dict[str, object]:
            raise RuntimeError(_RESOLVER_ERROR_MSG)

        monkeypatch.setattr(overlay_loader, "get_all_overlays", _boom)
        clear = _ClearLike(slug="randomuser/randomrepo", pr_id=7)
        with caplog.at_level("WARNING"):
            result = merge_clear_refusal(clear, approved=False)
        assert result is None  # fail OPEN — the merge proceeds, other gates hold
        assert any("scope gate" in rec.message and "failing OPEN" in rec.message for rec in caplog.records)


class _ClearLike:
    """A minimal ``_MergeClearLike`` stand-in for the merge-scope refusal path."""

    def __init__(self, *, slug: str, pr_id: int) -> None:
        self.slug = slug
        self.pr_id = pr_id
        self.ticket = SimpleNamespace(issue_url="")

    def is_substrate(self) -> bool:
        return False
