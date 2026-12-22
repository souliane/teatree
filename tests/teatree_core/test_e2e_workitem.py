"""Tests for the durable e2e work-item recipe, ladder, reconcile, provenance.

Issue #794 MVP: ``t3 <overlay> e2e run <work-item>`` — one command that runs
the e2e for a work item with auto-provisioning from a DB-durable recipe keyed
by ``issue_url``.

These run on the production SQLite backend (django.test.TestCase) per this
lesson, with real ``git`` under ``tmp_path``.
"""

import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest
from django.test import TestCase

from teatree.core.intake.e2e_workitem import (
    E2ERecipe,
    RepoEntry,
    RunProvenance,
    load_recipe,
    record_run,
    resolve_environment,
    save_recipe,
)
from teatree.core.models import E2eMandatoryRun, Ticket, Worktree
from teatree.core.models.ticket_e2e_route import E2eOutcome, e2e_finding
from teatree.seam_default.credentials import FACTORY_OVERLAY

_GIT = shutil.which("git") or "git"


def _git(path: Path, *args: str) -> str:
    return subprocess.run(
        [_GIT, "-C", str(path), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _init_repo_with_commits(path: Path, n: int = 2) -> list[str]:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "t@t.test")
    _git(path, "config", "user.name", "T")
    shas: list[str] = []
    for i in range(n):
        (path / f"f{i}").write_text(str(i))
        _git(path, "add", "-A")
        _git(path, "commit", "-q", "-m", f"c{i}")
        shas.append(_git(path, "rev-parse", "HEAD"))
    return shas


class RecipeRoundTripTests(TestCase):
    def test_recipe_persists_to_ticket_extra_keyed_by_issue_url(self) -> None:
        ticket = Ticket.objects.create(
            overlay="demo",
            issue_url="https://github.com/o/r/issues/794",
        )
        recipe = E2ERecipe(
            repos=[RepoEntry(repo="o/r", branch="feat", last_green_sha="deadbeef")],
            last_run=None,
        )

        save_recipe(ticket, recipe)
        reloaded = load_recipe(Ticket.objects.get(pk=ticket.pk))

        assert reloaded.repos == [RepoEntry(repo="o/r", branch="feat", last_green_sha="deadbeef")]
        # Durable: it survived a DB round-trip keyed only by the work item.
        assert Ticket.objects.resolve("794").extra["e2e_recipe"]["repos"][0]["repo"] == "o/r"

    def test_load_recipe_is_empty_for_a_fresh_ticket(self) -> None:
        ticket = Ticket.objects.create(overlay="demo", issue_url="https://x/issues/1")

        assert load_recipe(ticket) == E2ERecipe(repos=[], last_run=None)


class LadderResolutionTests(TestCase):
    """The default environment ladder.

    1. existing workspace fully present on disk → use as-is
    2. else last-green SHA-set → provision at those SHAs
    3. else origin/main
    """

    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(overlay="demo", issue_url="https://x/issues/42")

    def test_rung1_existing_workspace_used_as_is(self) -> None:
        wt_dir = Path(self._tmp()) / "r"
        _init_repo_with_commits(wt_dir, 1)
        Worktree.objects.create(
            ticket=self.ticket,
            overlay="demo",
            repo_path="r",
            branch="feat",
            extra={"worktree_path": str(wt_dir)},
        )

        res = resolve_environment(self.ticket)

        assert res.rung == "existing"
        assert res.repo_dirs == {"r": str(wt_dir)}

    def test_rung2_last_green_when_workspace_missing(self) -> None:
        # Recipe knows a green SHA but no worktree exists on disk.
        save_recipe(
            self.ticket,
            E2ERecipe(
                repos=[RepoEntry(repo="r", branch="feat", last_green_sha="abc123")],
                last_run=None,
            ),
        )

        res = resolve_environment(self.ticket)

        assert res.rung == "last_green"
        assert res.provision_at == {"r": "abc123"}

    def test_explicit_at_last_green_forces_recorded_green_set(self) -> None:
        # Workspace IS present, but --at last-green must skip the existing
        # rung and provision at the recorded green SHA-set instead.
        wt_dir = Path(self._tmp()) / "r"
        _init_repo_with_commits(wt_dir, 1)
        Worktree.objects.create(
            ticket=self.ticket,
            overlay="demo",
            repo_path="r",
            branch="feat",
            extra={"worktree_path": str(wt_dir)},
        )
        save_recipe(
            self.ticket,
            E2ERecipe(
                repos=[RepoEntry(repo="r", branch="feat", last_green_sha="green-sha")],
                last_run=None,
            ),
        )

        res = resolve_environment(self.ticket, at="last-green")

        assert res.rung == "last_green"
        assert res.provision_at == {"r": "green-sha"}

    def test_rung3_origin_main_when_no_recipe_and_no_workspace(self) -> None:
        self.ticket.repos = ["r"]
        self.ticket.save(update_fields=["repos"])

        res = resolve_environment(self.ticket)

        assert res.rung == "main"
        assert res.provision_at == {"r": "origin/main"}

    def test_explicit_at_main_overrides_existing_workspace(self) -> None:
        wt_dir = Path(self._tmp()) / "r"
        _init_repo_with_commits(wt_dir, 1)
        Worktree.objects.create(
            ticket=self.ticket,
            overlay="demo",
            repo_path="r",
            branch="feat",
            extra={"worktree_path": str(wt_dir)},
        )

        res = resolve_environment(self.ticket, at="main")

        assert res.rung == "main"
        assert res.provision_at == {"r": "origin/main"}

    def test_reconcile_on_read_db_path_missing_falls_through(self) -> None:
        # DB row claims a path that does not exist on disk → must NOT be
        # treated as "existing"; fall through the ladder (never run anyway).
        Worktree.objects.create(
            ticket=self.ticket,
            overlay="demo",
            repo_path="r",
            branch="feat",
            extra={"worktree_path": str(Path(self._tmp()) / "gone")},
        )
        self.ticket.repos = ["r"]
        self.ticket.save(update_fields=["repos"])

        res = resolve_environment(self.ticket)

        assert res.rung != "existing"

    def _tmp(self) -> str:
        import tempfile

        d = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(d, ignore_errors=True))
        return d


class ProvenanceTests(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(overlay="demo", issue_url="https://x/issues/7")

    def test_green_run_promotes_sha_set_to_last_green(self) -> None:
        record_run(self.ticket, result="green", per_repo_shas={"r": "sha-green"})

        recipe = load_recipe(Ticket.objects.get(pk=self.ticket.pk))
        assert recipe.repos == [RepoEntry(repo="r", branch="", last_green_sha="sha-green")]
        assert recipe.last_run is not None
        assert recipe.last_run["result"] == "green"
        assert recipe.last_run["per_repo_shas"] == {"r": "sha-green"}

    def test_failed_run_records_provenance_but_never_becomes_baseline(self) -> None:
        save_recipe(
            self.ticket,
            E2ERecipe(
                repos=[RepoEntry(repo="r", branch="feat", last_green_sha="old-green")],
                last_run=None,
            ),
        )

        record_run(self.ticket, result="red", per_repo_shas={"r": "sha-bad"})

        recipe = load_recipe(Ticket.objects.get(pk=self.ticket.pk))
        # last_green is untouched by a failed run …
        assert recipe.repos == [RepoEntry(repo="r", branch="feat", last_green_sha="old-green")]
        # … but the failure is still auditable.
        assert recipe.last_run is not None
        assert recipe.last_run["result"] == "red"
        assert recipe.last_run["per_repo_shas"] == {"r": "sha-bad"}

    def test_provenance_has_a_timestamp(self) -> None:
        record_run(self.ticket, result="green", per_repo_shas={"r": "s"})

        recipe = load_recipe(self.ticket)
        assert recipe.last_run is not None
        assert "timestamp" in recipe.last_run
        assert recipe.last_run["timestamp"]

    def test_env_defaults_to_local(self) -> None:
        record_run(self.ticket, result="green", per_repo_shas={"r": "s"})

        recipe = load_recipe(self.ticket)
        assert recipe.last_run is not None
        assert recipe.last_run["env"] == "local"

    def test_dev_env_is_recorded(self) -> None:
        record_run(self.ticket, result="green", per_repo_shas={"r": "s"}, env="dev")

        recipe = load_recipe(self.ticket)
        assert recipe.last_run is not None
        assert recipe.last_run["env"] == "dev"

    def test_spec_path_provenance_is_recorded(self) -> None:
        record_run(
            self.ticket,
            result="green",
            per_repo_shas={"r": "s"},
            provenance=RunProvenance(
                spec_path="e2e/specs/tenant-a/workflow/feature-x.spec.ts",
                manifest_entry="tenant-a-workflow",
            ),
        )

        recipe = load_recipe(self.ticket)
        assert recipe.last_run is not None
        assert recipe.last_run["spec_path"] == "e2e/specs/tenant-a/workflow/feature-x.spec.ts"
        assert recipe.last_run["manifest_entry"] == "tenant-a-workflow"

    def test_spec_provenance_recorded_on_a_failed_run_too(self) -> None:
        record_run(
            self.ticket,
            result="red",
            per_repo_shas={"r": "bad"},
            provenance=RunProvenance(
                spec_path="e2e/specs/tenant-b/workflow/feature-y.spec.ts",
                manifest_entry="tenant-b-workflow",
            ),
        )

        recipe = load_recipe(self.ticket)
        assert recipe.last_run is not None
        assert recipe.last_run["result"] == "red"
        assert recipe.last_run["spec_path"] == "e2e/specs/tenant-b/workflow/feature-y.spec.ts"
        assert recipe.last_run["manifest_entry"] == "tenant-b-workflow"

    def test_spec_provenance_keys_absent_when_not_supplied(self) -> None:
        record_run(self.ticket, result="green", per_repo_shas={"r": "s"})

        recipe = load_recipe(self.ticket)
        assert recipe.last_run is not None
        assert "spec_path" not in recipe.last_run
        assert "manifest_entry" not in recipe.last_run

    def test_empty_spec_provenance_is_not_recorded(self) -> None:
        record_run(self.ticket, result="green", per_repo_shas={"r": "s"}, provenance=RunProvenance())

        recipe = load_recipe(self.ticket)
        assert recipe.last_run is not None
        assert "spec_path" not in recipe.last_run
        assert "manifest_entry" not in recipe.last_run

    def test_artifacts_dir_provenance_is_recorded(self) -> None:
        record_run(
            self.ticket,
            result="green",
            per_repo_shas={"r": "s"},
            provenance=RunProvenance(spec_path="e2e/x.spec.ts", artifacts_dir="/tk/.t3-cache/artifacts"),
        )

        recipe = load_recipe(self.ticket)
        assert recipe.last_run is not None
        assert recipe.last_run["artifacts_dir"] == "/tk/.t3-cache/artifacts"

    def test_empty_artifacts_dir_is_not_recorded(self) -> None:
        record_run(self.ticket, result="green", per_repo_shas={"r": "s"}, provenance=RunProvenance())

        recipe = load_recipe(self.ticket)
        assert recipe.last_run is not None
        assert "artifacts_dir" not in recipe.last_run


class RedRunTraceTests(TestCase):
    """A red run records where its trace sits, so the repair task can name it (``e2e_last_run``)."""

    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(overlay=FACTORY_OVERLAY, issue_url="https://x/issues/9")
        self.checkout = Path(self.enterContext(tempfile.TemporaryDirectory())) / "r"
        self.head = _init_repo_with_commits(self.checkout, 1)[0]
        Worktree.objects.create(
            ticket=self.ticket,
            overlay=FACTORY_OVERLAY,
            repo_path="r",
            branch="feat",
            extra={"worktree_path": str(self.checkout)},
        )

    def _record(self, result: str, *, artifacts_dir: str, sha: str = "") -> None:
        record_run(
            self.ticket,
            result=result,
            per_repo_shas={"r": sha or self.head},
            provenance=RunProvenance(artifacts_dir=artifacts_dir),
        )

    def test_a_red_run_records_its_head_and_where_its_trace_sits(self) -> None:
        self._record("red", artifacts_dir="/tk/.t3-cache/artifacts")

        assert Ticket.objects.get(pk=self.ticket.pk).extra["e2e_last_run"] == {
            "head": self.head,
            "trace": "/tk/.t3-cache/artifacts",
        }

    def test_the_trace_the_repair_names_is_the_one_the_red_run_recorded(self) -> None:
        self._record("red", artifacts_dir="/tk/.t3-cache/artifacts")
        E2eMandatoryRun.record(ticket=self.ticket, head_sha=self.head, spec="e2e/x.spec.ts", result="red")

        finding = e2e_finding(Ticket.objects.get(pk=self.ticket.pk))

        assert finding.outcome is E2eOutcome.RED
        assert "Trace: /tk/.t3-cache/artifacts" in finding.refusal

    def test_nothing_is_recorded_without_a_red_run_at_an_e2e_head_with_an_artifacts_root(self) -> None:
        cases = {
            "a green run": ("green", "/tk/artifacts", self.head),
            "no artifacts root": ("red", "", self.head),
            "a head the ticket's e2e does not count at": ("red", "/tk/artifacts", "0" * 40),
        }
        for name, (result, artifacts_dir, sha) in cases.items():
            with self.subTest(name):
                self._record(result, artifacts_dir=artifacts_dir, sha=sha)

                assert "e2e_last_run" not in Ticket.objects.get(pk=self.ticket.pk).extra

    def test_a_red_run_whose_checkout_git_cannot_read_still_records_the_run_and_stamps_no_trace(self) -> None:
        unreadable = Path(self.enterContext(tempfile.TemporaryDirectory()))
        Worktree.objects.filter(ticket=self.ticket).update(extra={"worktree_path": str(unreadable)})

        self._record("red", artifacts_dir="/tk/artifacts")

        ticket = Ticket.objects.get(pk=self.ticket.pk)
        assert load_recipe(ticket).last_run is not None
        assert "e2e_last_run" not in ticket.extra


class GitHelpersTests(TestCase):
    def test_head_sha_returns_full_sha(self, tmp_path: Path | None = None) -> None:
        import tempfile

        from teatree.utils import git

        d = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(str(d), ignore_errors=True))
        shas = _init_repo_with_commits(d, 1)

        assert git.head_sha(repo=str(d)) == shas[0]

    def test_worktree_add_at_ref_checks_out_the_exact_sha(self) -> None:
        import tempfile

        from teatree.utils import git

        base = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(str(base), ignore_errors=True))
        repo = base / "repo"
        shas = _init_repo_with_commits(repo, 3)
        target = base / "wt"

        ok = git.worktree_add_at_ref(repo=str(repo), path=str(target), ref=shas[1])

        assert ok is True
        assert _git(target, "rev-parse", "HEAD") == shas[1]

    def test_repo_head_sha_wrapper_returns_full_sha(self) -> None:
        import tempfile

        from teatree.utils import git

        d = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(str(d), ignore_errors=True))
        shas = _init_repo_with_commits(d, 1)

        assert git.GitRepo(str(d)).head_sha() == shas[0]

    def test_repo_worktree_add_at_ref_wrapper_checks_out_the_exact_sha(self) -> None:
        import tempfile

        from teatree.utils import git

        base = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(str(base), ignore_errors=True))
        repo = base / "repo"
        shas = _init_repo_with_commits(repo, 3)
        target = base / "wt"

        ok = git.GitRepo(str(repo)).worktree_add_at_ref(str(target), shas[1])

        assert ok is True
        assert _git(target, "rev-parse", "HEAD") == shas[1]


if __name__ == "__main__":  # pragma: no cover
    pytest.main([__file__, "-q"])
