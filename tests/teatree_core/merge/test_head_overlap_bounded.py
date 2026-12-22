"""One slow git read cannot hang a merge, and a head that cannot merge first is never compared at all.

Real git objects and a real `git` on PATH (a shim that sleeps on one head); only the forge list is a recording fake.
"""

import os
import shutil
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.merge import execution
from teatree.core.merge.authorization import MergePrecheck
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.merge.errors import MergePreconditionError
from teatree.core.models import MergeClear, Ticket
from teatree.core.worktree.branch_currency import predict_merge_conflicts
from tests.teatree_core.merge.overlap_helpers import RecordingForge, commit, git
from tests.teatree_core.merge.test_execution import _SHA, _SLUG, _clear, _QueryOnForge

_BUDGET_SECONDS = 10
_SHIM_SLEEP_SECONDS = 15
_REAL_GIT = shutil.which("git") or "/usr/bin/git"
_NEWEST = 200
_SLOW = 148


def _repo_with_heads(tmp_path: Path, numbers: list[int]) -> tuple[Path, dict[int, str]]:
    repo = tmp_path / "clone"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    git(repo, "add", ".")
    commit(repo, "base")
    shas = {}
    for number in numbers:
        git(repo, "checkout", "-q", "-b", f"pr-{number}", "main")
        (repo / f"file{number}.txt").write_text(f"{number}\n", encoding="utf-8")
        git(repo, "add", ".")
        commit(repo, f"pr {number}")
        shas[number] = git(repo, "rev-parse", "HEAD")
    return repo, shas


def _git_that_sleeps_on(sha: str, tmp_path: Path) -> str:
    shim = tmp_path / "bin" / "git"
    shim.parent.mkdir()
    shim.write_text(
        f'#!/bin/sh\ncase "$*" in *merge-tree*{sha}*) sleep {_SHIM_SLEEP_SECONDS};; esac\nexec {_REAL_GIT} "$@"\n'
    )
    shim.chmod(0o755)
    return f"{shim.parent}{os.pathsep}{os.environ['PATH']}"


@pytest.mark.real_open_heads
class TestAnOverlapCheckThatCannotFinishRefusesTheMergeInsteadOfHanging(TestCase):
    def test_a_slow_comparison_refuses_naming_the_pair_and_a_head_that_cannot_merge_first_is_not_compared(self) -> None:
        tmp_path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        clean = list(range(101, 141))
        drafts, unmergeable, stale = [141, 142], [143, 144], 145
        repo, shas = _repo_with_heads(tmp_path, [*clean, *drafts, *unmergeable, stale, _SLOW, _NEWEST])
        raw = [
            {"number": number, "head": {"sha": sha}, "body": "", "target_branch": "main"}
            for number, sha in shas.items()
        ]
        for entry in raw:
            entry["draft"] = entry["number"] in drafts
            entry["has_conflicts"] = entry["number"] in unmergeable
            entry["target_branch"] = "deleted-release" if entry["number"] == stale else "main"
        clear = _clear(
            Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED), slug=_SLUG, pr_id=_NEWEST
        )
        executed: list[object] = []

        started = time.monotonic()
        with (
            patch.dict(os.environ, {"PATH": _git_that_sleeps_on(shas[_SLOW], tmp_path)}),
            patch.object(execution, "assert_merge_provenance_trusted"),
            patch.object(execution, "resolve_pr_repo_slug", return_value=_SLUG),
            patch.object(execution, "resolve_host_kind", return_value="github"),
            patch.object(execution, "_reconcile_slug_against_reviewed_sha", return_value=_SLUG),
            patch.object(execution, "assert_merge_preconditions", return_value=MergePrecheck(verified_sha=_SHA)),
            patch.object(CodeHostQuery, "for_ref", side_effect=lambda ref: _QueryOnForge(ref, RecordingForge(raw))),
            patch.object(execution, "execute_bound_merge", side_effect=lambda **kw: executed.append(kw) or _SHA),
            patch("teatree.core.merge.head_overlap.matching_clone", return_value=repo),
            patch("teatree.core.merge.head_overlap.GIT_READ_TIMEOUT_SECONDS", 1.0),
            patch("teatree.core.worktree.branch_currency.GIT_READ_TIMEOUT_SECONDS", 1.0),
            patch("teatree.core.merge.head_overlap.predict_merge_conflicts", wraps=predict_merge_conflicts) as predict,
            pytest.raises(MergePreconditionError) as refused,
        ):
            execution.merge_ticket_pr(clear=clear, executing_loop_identity="merge-loop")
        elapsed = time.monotonic() - started

        assert elapsed < _BUDGET_SECONDS
        assert f"{_SLUG}#{_SLOW}" in str(refused.value)
        assert "timed out" in str(refused.value)
        assert executed == []
        assert MergeClear.objects.get(pk=clear.pk).consumed_at is None
        assert {call.args[2] for call in predict.call_args_list} == {shas[number] for number in [*clean, _SLOW]}
