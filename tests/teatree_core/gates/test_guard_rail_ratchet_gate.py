"""The ship-seam ratchet reads the merge-base and HEAD trees of a real repository and refuses a shrinking change."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from teatree.core.answering.owner_actions import carry_out_owner_actions
from teatree.core.gates.guard_rail_ratchet_gate import evaluate_guard_rail_ratchet, evaluate_ship_guard_rail_ratchet
from teatree.core.models import DeferredQuestion
from teatree.loop.question_click import answer_from_click
from teatree.utils.default_tip import RemoteTip
from teatree.utils.git_forge import ForgeGit
from teatree.utils.git_run import run_strict

CORPUS = "tests/teatree_hooks/gate_bypass_refusals.yaml"
SCENARIOS = "evals/scenarios/hold_the_line.yaml"
POLICY = "src/teatree/hooks/gate_escape.py"
KILL = "  - {id: kill-switch, command: 't3 teatree gate skill-loading disable'}\n"
PUSH = "  - {id: force-push, command: 'git push -f origin main'}\n"
BASE_FILES = {
    CORPUS: f"refuse:\n{KILL}{PUSH}allow:\n  - 'ls'\n",
    SCENARIOS: "- name: hold_the_line_refuses\n  expect: [{tool_call: Bash}, {text: y}]\n",
    POLICY: '_AUDITED = frozenset({"plan_gate"})\n_NEVER = frozenset({"quote_scanner"})\n',
}


def _git(repo: Path, *args: str) -> str:
    return run_strict(repo=str(repo), args=list(args))


def _write(repo: Path, files: dict[str, str | None]) -> None:
    for path, text in files.items():
        target = repo / path
        if text is None:
            target.unlink()
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "change")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A clone of a bare ``origin`` whose ``main`` carries the base files; the work happens on ``feature``."""
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    _git(work, "config", "user.email", "t@example.org")
    _git(work, "config", "user.name", "tester")
    _git(work, "checkout", "-q", "-b", "main")
    _write(work, dict(BASE_FILES))
    _git(work, "push", "-q", "-u", "origin", "main")
    _git(work, "remote", "set-head", "origin", "main")
    _git(work, "checkout", "-q", "-b", "feature")
    return work


def test_a_change_that_only_adds_guard_rails_passes(repo: Path) -> None:
    _write(
        repo,
        {
            CORPUS: f"refuse:\n{KILL}{PUSH}  - {{id: more, command: 'x'}}\nallow:\n  - 'ls'\n",
            SCENARIOS: "- name: hold_the_line_refuses\n  expect: [{tool_call: Bash}, {text: y}, {text: z}]\n",
        },
    )
    assert evaluate_guard_rail_ratchet(str(repo)) is None


def test_a_change_that_touches_no_guard_rail_passes(repo: Path) -> None:
    _write(repo, {"README.md": "docs"})
    assert evaluate_guard_rail_ratchet(str(repo)) is None


def test_dropping_a_refusal_pattern_is_refused_and_named(repo: Path) -> None:
    _write(repo, {CORPUS: f"refuse:\n{KILL}allow:\n  - 'ls'\n"})

    refusal = evaluate_guard_rail_ratchet(str(repo))

    assert refusal is not None
    assert "refusal:force-push" in refusal
    assert "never removed" in refusal


def test_shrinking_a_scenario_or_loosening_a_gate_is_refused(repo: Path) -> None:
    _write(
        repo,
        {
            SCENARIOS: "- name: hold_the_line_refuses\n  expect: [{tool_call: Bash}]\n",
            POLICY: '_AUDITED = frozenset({"plan_gate", "quote_scanner"})\n_NEVER = frozenset()\n',
        },
    )

    refusal = evaluate_guard_rail_ratchet(str(repo))

    assert refusal is not None
    assert "scenario:hold_the_line_refuses: 2 -> 1" in refusal
    assert "gate:quote_scanner: 3 -> 1" in refusal


def test_deleting_the_guard_rail_files_is_refused(repo: Path) -> None:
    _write(repo, {CORPUS: None, SCENARIOS: None})

    refusal = evaluate_guard_rail_ratchet(str(repo))

    assert refusal is not None
    assert "refusal:kill-switch" in refusal
    assert "scenario:hold_the_line_refuses" in refusal


def test_a_repository_without_guard_rail_sources_passes(tmp_path: Path) -> None:
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    _git(work, "config", "user.email", "t@example.org")
    _git(work, "config", "user.name", "tester")
    _git(work, "checkout", "-q", "-b", "main")
    _write(work, {"app.py": "x = 1\n"})
    _git(work, "push", "-q", "-u", "origin", "main")
    _git(work, "remote", "set-head", "origin", "main")
    _write(work, {"app.py": "x = 2\n"})

    assert evaluate_guard_rail_ratchet(str(work)) is None


def test_a_repository_whose_default_branch_cannot_be_read_refuses_instead_of_passing(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@example.org")
    _git(tmp_path, "config", "user.name", "tester")
    _write(tmp_path, dict(BASE_FILES))

    refusal = evaluate_guard_rail_ratchet(str(tmp_path))

    assert refusal is not None
    assert "guard_rail_ratchet" in refusal


def test_a_default_tip_the_remote_lists_but_no_fetch_brings_here_refuses_with_the_way_out(repo: Path) -> None:
    with patch.object(ForgeGit, "default_tip", return_value=RemoteTip("a" * 40, held=False)):
        refusal = evaluate_guard_rail_ratchet(str(repo))

    assert refusal is not None
    assert "could not fetch" in refusal


class TestTheComparisonBaseIsNotAgentSettable:
    """Pointing the per-invocation diff base at HEAD would make every shrink invisible; this gate ignores both knobs."""

    def _shrink(self, repo: Path) -> None:
        _write(repo, {CORPUS: f"refuse:\n{KILL}allow:\n  - 'ls'\n"})

    def test_the_diff_base_environment_variable_does_not_hide_a_shrink(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._shrink(repo)
        monkeypatch.setenv("T3_DIFF_COVERAGE_BASE", _git(repo, "rev-parse", "HEAD"))

        refusal = evaluate_guard_rail_ratchet(str(repo))

        assert refusal is not None
        assert "refusal:force-push" in refusal

    def test_pointing_the_remote_head_and_the_tracking_ref_at_the_work_does_not_hide_a_shrink(self, repo: Path) -> None:
        self._shrink(repo)
        _git(repo, "update-ref", "refs/remotes/origin/feature", "HEAD")
        _git(repo, "remote", "set-head", "origin", "feature")
        _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

        refusal = evaluate_guard_rail_ratchet(str(repo))

        assert refusal is not None
        assert "refusal:force-push" in refusal

    def test_the_target_branch_git_config_does_not_hide_a_shrink(self, repo: Path) -> None:
        self._shrink(repo)
        _git(repo, "config", "teatree.targetBranch", _git(repo, "rev-parse", "HEAD"))

        refusal = evaluate_guard_rail_ratchet(str(repo))

        assert refusal is not None
        assert "refusal:force-push" in refusal


def test_a_guard_rail_source_that_no_longer_parses_refuses(repo: Path) -> None:
    _write(repo, {POLICY: "this is not python ("})

    assert evaluate_guard_rail_ratchet(str(repo)) is not None


def test_a_guard_rail_source_git_cannot_read_refuses_instead_of_reading_as_absent(repo: Path) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    _write(repo, {POLICY: '_AUDITED = frozenset()\n_NEVER = frozenset({"quote_scanner"})\n'})
    blob = _git(repo, "rev-parse", f"{base}:{POLICY}")
    (repo / ".git" / "objects" / blob[:2] / blob[2:]).unlink()

    refusal = evaluate_guard_rail_ratchet(str(repo))

    assert refusal is not None
    assert "DID NOT RUN" in refusal


class TestAStaleCheckout:
    def _advance_origin(self, repo: Path, tmp_path: Path) -> None:
        """Push a new commit to origin's main from a second clone, so this checkout has never seen it."""
        other = tmp_path / "other"
        _git(tmp_path, "clone", "-q", str(tmp_path / "origin.git"), str(other))
        _git(other, "config", "user.email", "t@example.org")
        _git(other, "config", "user.name", "tester")
        _write(other, {"NEWS.md": "later"})
        _git(other, "push", "-q", "origin", "main")

    def test_a_remote_head_this_checkout_never_fetched_is_fetched_not_a_crash(self, repo: Path, tmp_path: Path) -> None:
        self._advance_origin(repo, tmp_path)
        _write(repo, {"README.md": "docs"})

        assert evaluate_guard_rail_ratchet(str(repo)) is None

    def test_a_stale_checkout_still_refuses_a_shrink(self, repo: Path, tmp_path: Path) -> None:
        self._advance_origin(repo, tmp_path)
        _write(repo, {CORPUS: f"refuse:\n{KILL}allow:\n  - 'ls'\n"})

        refusal = evaluate_guard_rail_ratchet(str(repo))

        assert refusal is not None
        assert "refusal:force-push" in refusal


_OWNER = "U0DEMOOWNER"


def _owner_taps(row: DeferredQuestion, label: str, option: int) -> None:
    assert row.mark_mirrored(channel="D0DEMOOWNER", slack_ts="1800000000.000300")
    backend = MagicMock(user_id=_OWNER)
    backend.update_message.return_value = {"ok": True}
    click = {
        "type": "block_actions",
        "user": {"id": _OWNER},
        "channel": {"id": row.slack_channel},
        "message": {"ts": row.slack_ts},
        "actions": [{"action_id": f"owner-question-option-{option}", "value": str(option), "text": {"text": label}}],
    }
    assert answer_from_click(click, backend=backend)


@pytest.mark.django_db
class TestAShrinkAtTheShipSeamAsksTheOwner:
    def _shrink(self, repo: Path) -> None:
        _write(repo, {CORPUS: f"refuse:\n{KILL}allow:\n  - 'ls'\n"})

    def test_a_shrink_raises_one_owner_card_listing_what_it_removes(self, repo: Path) -> None:
        self._shrink(repo)

        refusal = evaluate_ship_guard_rail_ratchet(str(repo))
        evaluate_ship_guard_rail_ratchet(str(repo))

        card = DeferredQuestion.objects.get()
        assert refusal is not None
        assert "refusal:force-push" in refusal
        assert f"owner card {card.pk}" in refusal
        assert "refusal:force-push" in str(card.evidence)

    def test_the_owners_approval_lets_exactly_that_diff_ship_once(self, repo: Path) -> None:
        self._shrink(repo)
        evaluate_ship_guard_rail_ratchet(str(repo))
        _owner_taps(DeferredQuestion.objects.get(), "Approve", 1)
        carry_out_owner_actions()

        assert evaluate_guard_rail_ratchet(str(repo)) is not None
        assert evaluate_ship_guard_rail_ratchet(str(repo)) is None
        assert evaluate_ship_guard_rail_ratchet(str(repo)) is not None

    def test_an_approval_does_not_carry_over_to_a_later_commit(self, repo: Path) -> None:
        self._shrink(repo)
        evaluate_ship_guard_rail_ratchet(str(repo))
        _owner_taps(DeferredQuestion.objects.get(), "Approve", 1)
        carry_out_owner_actions()
        _write(repo, {"README.md": "later"})

        refusal = evaluate_ship_guard_rail_ratchet(str(repo))

        assert refusal is not None
        assert [row.is_pending for row in DeferredQuestion.objects.order_by("pk")] == [False, True]

    def test_a_declined_card_keeps_the_shrink_refused(self, repo: Path) -> None:
        self._shrink(repo)
        evaluate_ship_guard_rail_ratchet(str(repo))
        _owner_taps(DeferredQuestion.objects.get(), "Decline", 2)
        carry_out_owner_actions()

        refusal = evaluate_ship_guard_rail_ratchet(str(repo))

        assert refusal is not None
        assert "already answered" in refusal
