# test-path: cross-cutting
"""Source-clone resolution under ``find_clone_path`` and ``resolve_clone_path``.

Real git clones under ``tmp_path``; the only mocked thing is nothing. The
missing-workspace-dir case matters because the per-overlay ``workspace_dir``
default (``~/workspace/t3-workspaces/<overlay>/``) may not exist yet on a fresh
setup — clone resolution must degrade to "no clone" rather than crash.

A recorded ``extra['clone_path']`` is likewise a claim, not a fact: eleven of
twelve rows on a real host pointed at a directory the deploy had since moved away
from. Handed back verbatim, every git probe below it fails, and the redundancy
layers render that failure as an empty unique-commit list — the shape the
judgment skill reads as safe to delete.
"""

import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.config.settings import OverlayEntry
from teatree.core.modelkit.project_repo_identity import ProjectRepoIdentity
from teatree.core.models import Ticket, Worktree
from teatree.core.models.task_checkout import checkout_path_for
from teatree.core.worktree.clone_paths import (
    OwnRepoCheckout,
    clone_path_from_checkout,
    dispatch_detection_root,
    dispatch_worktree_root,
    ensure_declared_clone,
    find_clone_path,
    git_common_clone_dir,
    repair_stale_clone_path,
    resolve_clone_path,
    stored_clone_path,
)
from tests._overlay_answer import answering_overlays, overlay_entry_point
from tests.teatree_core.cleanup._shared import _run_git
from tests.teatree_core.fleet._git_origin import init_with_origin


def _init_clone(path: Path) -> Path:
    path.mkdir(parents=True)
    _run_git("init", "-q", "-b", "main", cwd=path)
    _run_git("config", "user.email", "t@t", cwd=path)
    _run_git("config", "user.name", "t", cwd=path)
    _run_git("commit", "--allow-empty", "-q", "-m", "init", cwd=path)
    return path


def test_returns_none_when_workspace_dir_does_not_exist(tmp_path: Path) -> None:
    missing = tmp_path / "workspace" / "t3-workspaces" / "myoverlay"
    assert find_clone_path(missing, "myrepo") is None


def test_resolves_literal_clone(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    _init_clone(workspace / "myrepo")
    assert find_clone_path(workspace, "myrepo") == workspace / "myrepo"


def test_resolves_namespaced_clone_by_basename(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    _init_clone(workspace / "souliane" / "teatree")
    assert find_clone_path(workspace, "teatree") == workspace / "souliane" / "teatree"


def test_returns_none_when_no_clone_matches(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    assert find_clone_path(workspace, "absent") is None


class _StoredClonePathCase(TestCase):
    """A real ``<workspace>/myrepo`` clone plus a row whose stored path is set per test."""

    @pytest.fixture(autouse=True)
    def _tmp_workspace(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.workspace = tmp_path / "workspace"
        self.clone = _init_clone(self.workspace / "myrepo")

    def _row(self, stored: str) -> Worktree:
        ticket = Ticket.objects.create(issue_url=f"https://example.com/issues/{Ticket.objects.count() + 3699}")
        extra = {"worktree_path": str(self.tmp_path / "wt")}
        if stored:
            extra["clone_path"] = stored
        return Worktree.objects.create(overlay="test", ticket=ticket, repo_path="myrepo", branch="feat-x", extra=extra)


class TestStoredClonePath(_StoredClonePathCase):
    def test_only_a_confirmed_checkout_is_handed_back(self) -> None:
        assert stored_clone_path(self._row(str(self.clone))) == self.clone
        assert stored_clone_path(self._row(str(self.tmp_path / "gone"))) is None
        assert stored_clone_path(self._row("")) is None


class TestResolveClonePath(_StoredClonePathCase):
    def test_stale_stored_path_falls_through_to_the_scan(self) -> None:
        row = self._row(str(self.tmp_path / "moved-away" / "souliane" / "myrepo"))

        assert resolve_clone_path(self.workspace, row) == self.clone

    def test_a_directory_that_is_not_a_checkout_is_not_trusted(self) -> None:
        not_a_checkout = self.tmp_path / "plain-dir"
        not_a_checkout.mkdir()

        assert resolve_clone_path(self.workspace, self._row(str(not_a_checkout))) == self.clone

    def test_a_live_stored_path_outside_the_workspace_is_preferred(self) -> None:
        elsewhere = _init_clone(self.tmp_path / "elsewhere" / "myrepo")

        assert resolve_clone_path(self.workspace, self._row(str(elsewhere))) == elsewhere

    def test_no_clone_anywhere_resolves_to_none(self) -> None:
        row = self._row(str(self.tmp_path / "gone"))
        row.repo_path = "ghostrepo"

        assert resolve_clone_path(self.workspace, row) is None

    def test_a_row_without_a_stored_path_still_scans(self) -> None:
        assert resolve_clone_path(self.workspace, self._row("")) == self.clone


class TestRepairStaleClonePath(_StoredClonePathCase):
    def test_a_stale_stored_path_is_rewritten_to_the_real_clone(self) -> None:
        row = self._row(str(self.tmp_path / "moved-away" / "myrepo"))

        assert repair_stale_clone_path(self.workspace, row) == self.clone
        row.refresh_from_db()
        assert row.extra["clone_path"] == str(self.clone)

    def test_a_live_stored_path_is_left_alone(self) -> None:
        elsewhere = _init_clone(self.tmp_path / "elsewhere" / "myrepo")
        row = self._row(str(elsewhere))

        assert repair_stale_clone_path(self.workspace, row) is None
        row.refresh_from_db()
        assert row.extra["clone_path"] == str(elsewhere)

    def test_a_stale_path_with_no_replacement_keeps_the_breadcrumb(self) -> None:
        stale = str(self.tmp_path / "gone")
        row = self._row(stale)
        row.repo_path = "ghostrepo"
        row.save(update_fields=["repo_path"])

        assert repair_stale_clone_path(self.workspace, row) is None
        row.refresh_from_db()
        assert row.extra["clone_path"] == stale, "blanking the row would erase the only record of the clone"


class TestGitIsAskedBeforeGuessingByName(_StoredClonePathCase):
    """A worktree git created is resolvable even when NO name matches it.

    Both name-based tiers miss a worktree made by a bare ``git worktree add``: it
    carries no recorded ``clone_path``, and its directory basename is whatever the
    operator typed rather than the repo. The resolution then landed on
    ``workspace / <basename>`` — a path that does not exist — so teardown reported
    "source repo missing" and removed nothing while still printing a cleaned line,
    and the redundancy probes reported the branch unverifiable. Git knows which
    clone a worktree belongs to; these pin that it is asked.
    """

    def _adhoc_worktree(self, name: str, branch: str) -> Path:
        wt = self.tmp_path / name
        _run_git("worktree", "add", "-q", "-b", branch, str(wt), cwd=self.clone)
        return wt

    def _row_for(self, wt: Path, *, repo_path: str) -> Worktree:
        ticket = Ticket.objects.create(issue_url=f"https://example.com/issues/{Ticket.objects.count() + 4801}")
        return Worktree.objects.create(
            overlay="test",
            ticket=ticket,
            repo_path=repo_path,
            branch="feat-y",
            extra={"worktree_path": str(wt)},
        )

    def test_git_common_clone_dir_names_the_clone(self) -> None:
        wt = self._adhoc_worktree("nothing-like-the-repo", "feat-y")

        assert git_common_clone_dir(str(wt)) == self.clone

    def test_a_non_worktree_path_resolves_to_none(self) -> None:
        assert git_common_clone_dir(str(self.tmp_path / "not-a-worktree")) is None

    def test_a_blank_path_never_resolves_to_the_calling_cwd(self) -> None:
        """``Path("")`` is ``.``, so a blank path would answer with the CLI's own repo.

        ``parametrize`` does not reach a ``TestCase`` method, so the two blank
        spellings are asserted directly rather than as separate cases.
        """
        assert git_common_clone_dir("") is None
        assert git_common_clone_dir("   ") is None

    def test_clone_path_from_checkout_requires_a_live_checkout(self) -> None:
        wt = self._adhoc_worktree("some-dir", "feat-y")

        assert clone_path_from_checkout(str(wt)) == self.clone

    def test_a_worktree_whose_basename_matches_no_repo_still_resolves(self) -> None:
        """The exact shape that made teardown a no-op: basename ≠ repo, no stored path."""
        wt = self._adhoc_worktree("tach-boundary", "feat-y")
        row = self._row_for(wt, repo_path="tach-boundary")

        assert resolve_clone_path(self.workspace, row) == self.clone

    def test_a_live_stored_path_still_wins_over_the_git_probe(self) -> None:
        wt = self._adhoc_worktree("some-dir", "feat-y")
        row = self._row_for(wt, repo_path="tach-boundary")
        other = _init_clone(self.tmp_path / "elsewhere")
        row.extra = {**(row.extra or {}), "clone_path": str(other)}
        row.save(update_fields=["extra"])

        assert resolve_clone_path(self.workspace, row) == other

    def test_a_row_whose_worktree_is_gone_falls_through_to_the_name_scan(self) -> None:
        row = self._row_for(self.tmp_path / "vanished", repo_path="myrepo")

        assert resolve_clone_path(self.workspace, row) == self.clone


class TestAFullNamespacePathResolvesTheFlatClone:
    """A multi-segment repo path must find the clone the container actually holds.

    A GitLab repo is recorded by its FULL namespace path — ``<group>/<subgroup>/<repo>``
    — while the containerized stack's clone root holds it FLAT, at ``<root>/<repo>``:
    ``ensure_clone`` clones to the literal ``clone_root / repo_name`` only when it has
    to clone at all, and a root seeded any other way (a link to a
    mounted-at-path-identity clone, an operator's own layout) is flat.

    ``find_clone_path`` probed the literal path and then ``<root>/*/<basename>`` one
    level deep, so the one place it never looked was ``<root>/<basename>`` — the flat
    root itself. Measured refusal, which left ``t3 <overlay> workspace ticket`` with no
    way to provision the repo and drove agents to a raw ``git worktree add`` whose
    orphan checkout carries no ``Worktree`` row:

        No git clone found or creatable for <group>/<subgroup>/<repo> under
        <clone-root> (looked at <clone-root>/<group>/<subgroup>/<repo> and
        one-level subdirs)
    """

    def test_a_two_segment_slug_resolves_a_clone_at_the_root(self, tmp_path: Path) -> None:
        workspace = tmp_path / "workspace"
        clone = _init_clone(workspace / "teatree")

        assert find_clone_path(workspace, "souliane/teatree") == clone

    def test_a_three_segment_gitlab_path_resolves_a_clone_at_the_root(self, tmp_path: Path) -> None:
        workspace = tmp_path / "workspace"
        clone = _init_clone(workspace / "widgets")

        assert find_clone_path(workspace, "some-group/some-subgroup/widgets") == clone

    def test_the_literal_namespaced_path_still_wins_over_the_flat_root(self, tmp_path: Path) -> None:
        """Two candidates: the exact path asked for must beat the basename fallback."""
        workspace = tmp_path / "workspace"
        literal = _init_clone(workspace / "souliane" / "teatree")
        _init_clone(workspace / "teatree")

        assert find_clone_path(workspace, "souliane/teatree") == literal

    def test_the_flat_root_wins_over_a_one_level_basename_match(self, tmp_path: Path) -> None:
        """The flat root is a more specific answer than a scan of every sibling namespace.

        A one-level match under an unrelated namespace may be a different repo of the
        same name, so the root — which the clone root's own
        layout puts there — is preferred over it.
        """
        workspace = tmp_path / "workspace"
        flat = _init_clone(workspace / "teatree")
        _init_clone(workspace / "someone-else" / "teatree")

        assert find_clone_path(workspace, "souliane/teatree") == flat

    def test_a_bare_basename_is_unchanged(self, tmp_path: Path) -> None:
        """Behaviour preservation: for a bare name the literal probe already IS the root."""
        workspace = tmp_path / "workspace"
        clone = _init_clone(workspace / "teatree")

        assert find_clone_path(workspace, "teatree") == clone

    def test_a_root_entry_that_is_not_a_checkout_is_not_a_match(self, tmp_path: Path) -> None:
        workspace = tmp_path / "workspace"
        (workspace / "widgets").mkdir(parents=True)
        namespaced = _init_clone(workspace / "some-group" / "widgets")

        assert find_clone_path(workspace, "some-group/some-subgroup/widgets") == namespaced


class TestDispatchDetectionRoot(TestCase):
    """Planning is queued beside provisioning, so a ticket with no worktree is the normal dispatch."""

    @pytest.fixture(autouse=True)
    def _clone_root(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp_path = tmp_path
        self.workspace = tmp_path / "clones"
        monkeypatch.setenv("T3_WORKSPACE_DIR", str(self.workspace))
        self.clone = self.workspace / "souliane" / "teatree"
        init_with_origin(self.clone, "https://example.com/souliane/teatree.git")

    def test_a_ticket_with_no_worktree_resolves_its_repo_clone(self) -> None:
        ticket = Ticket.objects.create(repos=["souliane/teatree"])

        assert dispatch_detection_root(ticket) == self.clone

    def test_project_lookup_can_select_any_named_repository(self) -> None:
        api = init_with_origin(self.workspace / "api", "https://example.com/acme/api.git")
        ticket = Ticket.objects.create(repos=["souliane/teatree", "acme/api"])

        assert OwnRepoCheckout(ticket).of_project("acme/api", allow_clone=True) == api

    def test_project_lookup_requires_the_ticket_to_name_the_repository(self) -> None:
        init_with_origin(self.workspace / "other/teatree", "https://example.com/other/teatree.git")
        ticket = Ticket.objects.create(repos=["souliane/teatree"])

        assert OwnRepoCheckout(ticket).of_project("other/teatree", allow_clone=True) is None

    def test_qualified_repo_with_no_origin_stays_unresolved(self) -> None:
        _init_clone(self.workspace / "acme" / "api")
        ticket = Ticket.objects.create(repos=["acme/api"])

        assert dispatch_detection_root(ticket) is None

    def test_qualified_repo_requires_a_matching_origin(self) -> None:
        candidate = init_with_origin(self.workspace / "other" / "api", "https://example.com/other/api.git")
        ticket = Ticket.objects.create(repos=["acme/api"])

        assert dispatch_detection_root(ticket) is None
        _run_git("remote", "set-url", "origin", "git@example.com:acme/api.git", cwd=candidate)
        assert dispatch_detection_root(ticket) == candidate

    def test_declared_alias_finds_only_its_project_by_either_spelling(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", repos=["payments"])
        declared = SimpleNamespace(repo_project_paths=lambda: {"payments": "acme/service"})
        alias = init_with_origin(self.workspace / "payments", "https://example.com/other/service.git")
        with patch("teatree.core.overlay_loader.get_overlay", return_value=declared):
            assert dispatch_detection_root(ticket) is None
            project = init_with_origin(self.workspace / "service", "https://example.com/acme/service.git")
            assert dispatch_detection_root(ticket) == project
            _run_git("remote", "set-url", "origin", "git@example.com:acme/service.git", cwd=alias)
            assert dispatch_detection_root(ticket) == alias

    def test_a_named_project_finds_a_clone_provisioned_under_its_declared_alias(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", repos=["acme/service"])
        declared = SimpleNamespace(repo_project_paths=lambda: {"payments": "acme/service"})
        alias = init_with_origin(self.workspace / "payments", "https://example.com/acme/service.git")

        with patch("teatree.core.overlay_loader.get_overlay", return_value=declared):
            assert dispatch_detection_root(ticket) == alias

    def test_a_bare_name_with_no_declared_project_cannot_identify_a_clone(self) -> None:
        init_with_origin(self.workspace / "api", "https://example.com/other/api.git")
        assert dispatch_detection_root(Ticket.objects.create(repos=["api"])) is None

    def test_an_outer_checkout_cannot_supply_the_candidates_origin(self) -> None:
        init_with_origin(self.workspace / "teatree", "https://example.com/other/teatree.git")
        outer = init_with_origin(self.tmp_path / "outer", "https://example.com/acme/teatree.git")
        ticket = Ticket.objects.create(repos=["acme/teatree"])
        with patch.dict(os.environ, {"GIT_DIR": str(outer / ".git"), "GIT_WORK_TREE": str(outer)}):
            assert dispatch_detection_root(ticket) is None

    def test_a_matching_origin_after_other_basename_matches_is_found(self) -> None:
        ticket = Ticket.objects.create(repos=["acme/api"])
        init_with_origin(self.workspace / "a/api", "https://example.com/other/api.git")
        correct = init_with_origin(self.workspace / "z/api", "https://example.com/acme/api.git")
        for spelling in ("api", "acme/api"):
            with self.subTest(spelling=spelling):
                assert dispatch_detection_root(ticket) == correct
                init_with_origin(self.workspace / spelling, "https://example.com/other/api.git")
        assert dispatch_detection_root(ticket) == correct

    def test_a_registered_worktree_with_another_origin_uses_the_ticket_clone(self) -> None:
        ticket = Ticket.objects.create(repos=["souliane/teatree"])
        checkout = init_with_origin(self.tmp_path / "wt", "https://example.com/other/teatree.git")
        Worktree.objects.create(ticket=ticket, repo_path="souliane/teatree", extra={"worktree_path": str(checkout)})

        assert dispatch_detection_root(ticket) == self.clone

    def test_a_row_for_a_different_project_cannot_replace_the_named_clone(self) -> None:
        ticket = Ticket.objects.create(repos=["souliane/teatree"])
        checkout = init_with_origin(self.tmp_path / "wt", "https://example.com/other/teatree.git")
        Worktree.objects.create(ticket=ticket, repo_path="other/teatree", extra={"worktree_path": str(checkout)})

        assert dispatch_detection_root(ticket) == self.clone

    def test_a_legacy_row_uses_the_named_project_to_recognize_its_worktree(self) -> None:
        checkout = init_with_origin(self.tmp_path / "wt", "https://example.com/souliane/teatree.git")
        ticket = Ticket.objects.create(repos=["souliane/teatree"])
        Worktree.objects.create(ticket=ticket, repo_path=str(checkout), extra={"worktree_path": str(checkout)})

        assert dispatch_detection_root(ticket) == checkout

    def test_an_adopted_checkout_of_a_bare_named_repository_keeps_its_execution_directory(self) -> None:
        checkout = self.tmp_path / "adopted"
        checkout.mkdir()
        _run_git("init", "-q", "-b", "main", cwd=checkout)
        ticket = Ticket.objects.create(repos=["scratchpad"])
        Worktree.objects.create(ticket=ticket, repo_path="scratchpad", extra={"worktree_path": str(checkout)})

        assert dispatch_worktree_root(ticket) == checkout

    def test_a_bare_named_checkout_with_another_projects_origin_is_not_the_tickets(self) -> None:
        checkout = init_with_origin(self.tmp_path / "wt", "https://example.com/other/scratchpad.git")
        ticket = Ticket.objects.create(repos=["scratchpad"])
        Worktree.objects.create(ticket=ticket, repo_path="scratchpad", extra={"worktree_path": str(checkout)})

        assert dispatch_worktree_root(ticket) is None

    def test_a_bare_name_still_needs_the_matching_origin_once_it_declares_a_forge_project(self) -> None:
        checkout = init_with_origin(self.tmp_path / "wt", "https://example.com/other/teatree.git")
        ticket = Ticket.objects.create(repos=["teatree"], overlay="t3-teatree")
        Worktree.objects.create(ticket=ticket, repo_path="teatree", extra={"worktree_path": str(checkout)})

        with patch(
            "teatree.core.worktree.clone_paths.project_repo_identity_for_ticket",
            return_value=ProjectRepoIdentity({"teatree": "souliane/teatree"}, ("teatree",)),
        ):
            assert dispatch_worktree_root(ticket) is None

    def test_qualified_repo_uses_the_trimmed_recorded_name(self) -> None:
        ticket = Ticket.objects.create(repos=["  souliane/teatree  "])

        assert dispatch_detection_root(ticket) == self.clone

    def test_an_existing_worktree_wins_over_the_clone(self) -> None:
        ticket = Ticket.objects.create(repos=["souliane/teatree"])
        checkout = init_with_origin(self.tmp_path / "wt", "https://example.com/souliane/teatree.git")
        Worktree.objects.create(
            overlay="t3-teatree", ticket=ticket, repo_path="souliane/teatree", extra={"worktree_path": str(checkout)}
        )

        assert dispatch_detection_root(ticket) == checkout

    def test_a_worktree_row_registered_at_the_home_directory_falls_back_to_the_clone(self) -> None:
        ticket = Ticket.objects.create(repos=["souliane/teatree"])
        Worktree.objects.create(
            overlay="t3-teatree", ticket=ticket, repo_path="home", extra={"worktree_path": str(Path.home())}
        )

        with self.assertLogs("teatree.core.worktree.clone_paths", level="WARNING") as logs:
            assert dispatch_detection_root(ticket) == self.clone
        assert "home directory" in logs.output[0]

    def test_a_pr_ticket_with_no_repos_resolves_the_clone_its_url_names(self) -> None:
        widgets = self.workspace / "acme" / "widgets"
        init_with_origin(widgets, "https://example.com/acme/widgets.git")
        ticket = Ticket.objects.create(overlay="t3-teatree", issue_url="https://github.com/acme/widgets/pull/5073")

        assert dispatch_detection_root(ticket) == widgets

    def test_a_url_only_ticket_skips_a_worktree_of_another_project(self) -> None:
        checkout = init_with_origin(self.tmp_path / "wt", "https://example.com/other/teatree.git")
        for url in ("https://github.com/souliane/teatree/issues/7", "https://github.com/souliane/teatree/pull/7"):
            with self.subTest(url=url):
                ticket = Ticket.objects.create(issue_url=url)
                Worktree.objects.create(
                    ticket=ticket, repo_path="other/teatree", extra={"worktree_path": str(checkout)}
                )

                assert dispatch_detection_root(ticket) == self.clone
                assert checkout_path_for(ticket) == ""

    def test_a_ticket_naming_no_repo_has_no_dispatch_clone(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", issue_url="architectural-review://teatree/2026-10-06")

        assert dispatch_detection_root(ticket) is None

    def test_a_named_repo_with_no_clone_is_none_not_another_repo(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", repos=["acme/absent"])

        assert dispatch_detection_root(ticket) is None

    def test_a_ticket_naming_no_repo_and_no_overlay_is_none_and_says_why(self) -> None:
        ticket = Ticket.objects.create(issue_url="slack://dm/1")

        with self.assertLogs("teatree.core.worktree.clone_paths", level="WARNING") as logs:
            assert dispatch_detection_root(ticket) is None
        assert "names no repo" in logs.output[0]


class TestSelfImproveDispatchDetectionRoot(TestCase):
    @pytest.fixture(autouse=True)
    def _repos(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.workspace = tmp_path / "clones"
        monkeypatch.setenv("T3_WORKSPACE_DIR", str(self.workspace))
        self.product = self.workspace / "acme" / "api"
        init_with_origin(self.product, "https://example.com/acme/api.git")
        (self.product / "pyproject.toml").write_text('[project]\ndependencies = ["fastapi>=0.115"]\n')
        self.package = tmp_path / "overlay-package"
        self.package.mkdir()
        (self.package / "manage.py").write_text("# django project\n")

    def _root(self, ticket: Ticket) -> Path | None:
        entries = [
            OverlayEntry(name="other", overlay_class="", project_path=self.product),
            OverlayEntry(name="t3-teatree", overlay_class="", project_path=self.package),
        ]
        with (
            patch("teatree.config.discover_overlays", return_value=entries),
            patch("teatree.core.worktree.clone_paths.get_overlay_for_ticket") as overlay,
        ):
            overlay.return_value.get_workspace_repos.return_value = ["acme/api"]
            return dispatch_detection_root(ticket)

    def test_repo_less_self_improve_uses_its_own_package_checkout(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", extra={"source": "self_improve"})

        assert self._root(ticket) == self.package

    def test_blank_recorded_name_leaves_self_improvement_scoped_to_its_package(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", repos=["  "], extra={"source": "self_improve"})

        assert self._root(ticket) == self.package

    def test_pathless_registry_entry_uses_installed_checkout_only_for_dispatch(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", extra={"source": "self_improve"})
        ep = overlay_entry_point("t3-teatree", "installed:Overlay")

        with (
            patch("teatree.config.discover_overlays", return_value=[OverlayEntry("t3-teatree", "")]),
            answering_overlays(ep),
            patch(
                "teatree.core.worktree.clone_paths.resolve_ep_project_path",
                return_value=self.package,
            ),
        ):
            assert dispatch_detection_root(ticket) == self.package

        with (
            patch("teatree.config.discover_overlays", return_value=[OverlayEntry("t3-teatree", "")]),
            answering_overlays(ep),
            patch("teatree.core.worktree.clone_paths.resolve_ep_project_path", return_value=None),
            self.assertLogs("teatree.core.worktree.clone_paths", level="WARNING"),
        ):
            assert dispatch_detection_root(ticket) is None

    def test_missing_package_checkout_never_falls_back_to_product(self) -> None:
        for entries in ([], [OverlayEntry("t3-teatree", "")], [OverlayEntry("t3-teatree", "", self.package / "gone")]):
            ticket = Ticket.objects.create(overlay="t3-teatree", extra={"source": "self_improve"})
            with (
                patch("teatree.config.discover_overlays", return_value=entries),
                answering_overlays(),
                patch("teatree.core.worktree.clone_paths.get_overlay_for_ticket") as overlay,
                self.assertLogs("teatree.core.worktree.clone_paths", level="WARNING") as logs,
            ):
                overlay.return_value.get_workspace_repos.return_value = ["acme/api"]
                assert dispatch_detection_root(ticket) is None
            assert "t3-teatree" in logs.output[0]

    def test_other_sources_need_a_repository_of_their_own(self) -> None:
        for extra in ({}, {"source": "intake"}, [], {"source": ["self_improve"]}):
            ticket = Ticket.objects.create(overlay="t3-teatree", extra=extra)
            assert self._root(ticket) is None

    def test_own_repo_issue_url_and_worktree_keep_precedence(self) -> None:
        repo = Ticket.objects.create(overlay="t3-teatree", repos=["acme/api"], extra={"source": "self_improve"})
        issue = Ticket.objects.create(
            overlay="t3-teatree", issue_url="https://github.com/acme/api/issues/1", extra={"source": "self_improve"}
        )
        worktree = Ticket.objects.create(overlay="t3-teatree", extra={"source": "self_improve"})
        checkout = init_with_origin(self.workspace / "ticket-worktree", "https://example.com/acme/api.git")
        Worktree.objects.create(
            overlay="t3-teatree", ticket=worktree, repo_path="acme/api", extra={"worktree_path": str(checkout)}
        )

        assert self._root(repo) == self.product
        assert self._root(issue) == self.product
        assert self._root(worktree) == checkout


class TestEnsureDeclaredClone(TestCase):
    _SLUG = "acme/payments-service"

    def setUp(self) -> None:
        self.workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"T3_WORKSPACE_DIR": str(self.workspace)}))

    def test_a_ticket_whose_overlay_is_not_installed_declares_no_remote(self) -> None:
        ticket = Ticket.objects.create(overlay="no-such-overlay")

        assert ensure_declared_clone(self._SLUG, ticket) is None
        assert list(self.workspace.iterdir()) == []

    def test_the_projects_clone_under_a_name_unlike_its_path_is_found_by_that_name(self) -> None:
        held = _init_clone(self.workspace / "payments")
        _run_git("remote", "add", "origin", f"https://gitlab.com/{self._SLUG}.git", cwd=held)
        declared = SimpleNamespace(repo_project_paths=lambda: {"payments": self._SLUG}, repo_clone_url=lambda _name: "")

        with patch("teatree.core.overlay_loader.get_overlay", return_value=declared):
            assert ensure_declared_clone(self._SLUG, Ticket.objects.create(overlay="t3-teatree")) == held
