"""Integration for the intake landscape survey gather (:mod:`teatree.core.intake.landscape_gather`).

Drives :func:`run_landscape` against a real ``git worktree`` under ``tmp_path``
(so the local worktree gather is real, not mocked) with the code host patched to
inject a fake forge. Proves the gather composes the survey and renders the
structured report, and that a missing code host degrades to a local-only survey
with a warning rather than aborting intake.
"""

from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.intake.landscape_gather import LandscapeForgeReadError, _workspace_worktree_paths, run_landscape
from teatree.types import RawAPIDict
from tests._git_repo import make_git_repo, run_git

_FACTORY = "teatree.core.intake.landscape_gather.code_host_from_overlay"
_OVERLAY = "teatree.core.intake.landscape_gather.get_overlay"


class _FakeHost:
    def __init__(
        self,
        *,
        my_prs: list[RawAPIDict],
        issues: list[RawAPIDict],
        merged_prs: list[RawAPIDict] | None = None,
    ) -> None:
        self._prs = my_prs
        self._issues = issues
        self._merged_prs = merged_prs or []

    def current_user(self) -> str:
        return "me"

    def list_my_prs(self, *, author: str, updated_after: str | None = None) -> list[RawAPIDict]:
        _ = (author, updated_after)
        return self._prs

    def list_my_merged_prs(self, *, author: str, updated_after: str | None = None) -> list[RawAPIDict]:
        _ = (author, updated_after)
        return self._merged_prs

    def list_assigned_issues(self, *, assignee: str, repo_slugs: tuple[str, ...] = ()) -> list[RawAPIDict]:
        _ = (assignee, repo_slugs)
        return self._issues

    def list_repo_open_issues(self, *, repo: str) -> list[RawAPIDict]:
        return []


class _RaisingHost:
    """A CONFIGURED code host whose forge read errors — the case a read failure is about.

    ``fail_on`` selects which read raises (``prs`` / ``issues`` / ``merged`` /
    ``user``); the others succeed, so each test isolates one read-error surface.
    """

    def __init__(self, *, fail_on: str) -> None:
        self._fail_on = fail_on

    def current_user(self) -> str:
        if self._fail_on == "user":
            msg = "gh api /user exited 1 (auth)"
            raise RuntimeError(msg)
        return "me"

    def list_my_prs(self, *, author: str, updated_after: str | None = None) -> list[RawAPIDict]:
        _ = (author, updated_after)
        if self._fail_on == "prs":
            msg = "gh search/issues exited 1 (rate limited)"
            raise RuntimeError(msg)
        return []

    def list_my_merged_prs(self, *, author: str, updated_after: str | None = None) -> list[RawAPIDict]:
        _ = (author, updated_after)
        if self._fail_on == "merged":
            msg = "gh search/issues exited 1 (rate limited)"
            raise RuntimeError(msg)
        return []

    def list_assigned_issues(self, *, assignee: str, repo_slugs: tuple[str, ...] = ()) -> list[RawAPIDict]:
        _ = (assignee, repo_slugs)
        if self._fail_on == "issues":
            msg = "gh search/issues exited 1 (network)"
            raise RuntimeError(msg)
        return []

    def list_repo_open_issues(self, *, repo: str) -> list[RawAPIDict]:
        return []


class _FakeReview:
    def merge_candidate_repo_slugs(self) -> list[str]:
        return ["owner/repo"]


class _FakeOverlay(_FakeReview):
    pass


class TestWorkspaceWorktreePaths(TestCase):
    @pytest.fixture(autouse=True)
    def _ws(self, tmp_path: Path) -> None:
        self.workspace = tmp_path / "workspace"
        self.workspace.mkdir()

    def test_enumerates_linked_worktrees_that_exist(self) -> None:
        main = make_git_repo(self.workspace / "main")
        linked = self.workspace / "linked"
        run_git(main, "worktree", "add", "-b", "feature", str(linked))

        paths = _workspace_worktree_paths(self.workspace)

        assert linked.resolve() in {p.resolve() for p in paths}

    def test_non_git_workspace_yields_empty(self) -> None:
        assert _workspace_worktree_paths(self.workspace / "not-a-repo") == []


class TestRunLandscape(TestCase):
    @pytest.fixture(autouse=True)
    def _ws(self, tmp_path: Path) -> None:
        self.workspace = tmp_path / "workspace"
        self.workspace.mkdir()
        # A worktree with an uncommitted change → in-flight local work.
        self.repo = make_git_repo(self.workspace / "repo")
        (self.repo / "dirty.txt").write_text("wip", encoding="utf-8")

    def test_composes_survey_with_prs_worktrees_and_recommendations(self) -> None:
        host = _FakeHost(
            my_prs=[{"url": "https://github.com/acme/app/pull/3", "title": "WIP (#50)"}],
            issues=[
                {"url": "https://github.com/acme/app/issues/50", "title": "in flight"},
                {"url": "https://github.com/acme/app/issues/99", "title": "genuine"},
            ],
        )
        with patch(_FACTORY, return_value=host), patch(_OVERLAY, return_value=_FakeOverlay()):
            report = run_landscape(self.workspace)

        assert any(wt["in_flight"] for wt in report["worktrees"])
        assert report["open_prs"][0]["url"] == "https://github.com/acme/app/pull/3"
        actions = {r["issue_url"]: r["action"] for r in report["recommendations"]}
        assert actions["https://github.com/acme/app/issues/50"] == "merge"
        assert actions["https://github.com/acme/app/issues/99"] == "keep"
        assert report["fix_first"] == {
            "defects": [],
            "more_defects": 0,
            "stuck": [],
            "more_stuck": 0,
            "unread": [],
        }

    def test_merged_pr_marks_referenced_issue_done_close(self) -> None:
        # The §1b resolved-but-open path: a MERGED PR names an open issue, so the
        # survey recommends CLOSE/done. Reachable ONLY because run_landscape wires
        # survey_merged_pr_issue_keys into the survey — revert that wiring and
        # this drops back to KEEP (the M1 anti-vacuity proof).
        host = _FakeHost(
            my_prs=[],
            merged_prs=[{"url": "https://github.com/acme/app/pull/7", "title": "ship it (#42)"}],
            issues=[{"url": "https://github.com/acme/app/issues/42", "title": "already shipped"}],
        )
        with patch(_FACTORY, return_value=host), patch(_OVERLAY, return_value=_FakeOverlay()):
            report = run_landscape(self.workspace)

        verdict = {r["issue_url"]: (r["disposition"], r["action"]) for r in report["recommendations"]}
        assert verdict["https://github.com/acme/app/issues/42"] == ("done", "close")

    def test_missing_code_host_degrades_to_local_only_with_warning(self) -> None:
        with patch(_FACTORY, return_value=None):
            report = run_landscape(self.workspace)

        assert report["open_prs"] == []
        assert report["recommendations"] == []
        assert any("no code host configured" in w for w in report["warnings"])
        # Local worktree landscape is still surveyed.
        assert len(report["worktrees"]) >= 1

    def test_configured_forge_read_error_fails_loud(self) -> None:
        # A CONFIGURED forge whose read errors must fail loud, not
        # return a confidently-empty survey. Anti-vacuity: on the pre-fix code
        # run_landscape RETURNED a report (with the error buried in `warnings`),
        # so this `raises` assertion goes RED before the fix and GREEN after.
        # Every read-error surface (open PRs, in-scope issues, merged PRs, the
        # current-user resolve) must fail loud, not just one.
        for fail_on in ("prs", "issues", "merged", "user"):
            with self.subTest(fail_on=fail_on):
                host = _RaisingHost(fail_on=fail_on)
                with (
                    patch(_FACTORY, return_value=host),
                    patch(_OVERLAY, return_value=_FakeOverlay()),
                    pytest.raises(LandscapeForgeReadError),
                ):
                    run_landscape(self.workspace)

    def test_healthy_forge_read_returns_report_not_raise(self) -> None:
        # The fail-loud fires ONLY on a read error — a host whose reads all
        # succeed returns a report, never raises (proves the guard is not
        # over-broad).
        host = _RaisingHost(fail_on="none")
        with patch(_FACTORY, return_value=host), patch(_OVERLAY, return_value=_FakeOverlay()):
            report = run_landscape(self.workspace)

        assert report["warnings"] == []
        assert report["open_prs"] == []

    def test_explicit_overlay_selects_its_host_and_repository_scope(self) -> None:
        host = _FakeHost(my_prs=[{"url": "https://github.com/acme/app/pull/3", "title": "Work"}], issues=[])

        def host_for(name: str | None) -> _FakeHost:
            assert name == "acme"
            return host

        def overlay_for(name: str | None) -> _FakeOverlay:
            assert name == "acme"
            return _FakeOverlay()

        with patch(_FACTORY, side_effect=host_for), patch(_OVERLAY, side_effect=overlay_for):
            report = run_landscape(self.workspace, overlay_name="acme")

        assert [pr["url"] for pr in report["open_prs"]] == ["https://github.com/acme/app/pull/3"]
