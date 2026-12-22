"""plan_currency FSM gate: coding unreachable without an adequate, current-HEAD-bound plan.

Keeps coding from starting on a thin or stale plan. Two anti-vacuity proofs. First, a
plan bound to a STALE base whose intervening commits touch a DECLARED seam is treated
ABSENT, so code() / schedule_coding refuse (test_code_refused_when_stale,
test_schedule_coding_refused_when_stale) — proven load-bearing by
test_gate_is_load_bearing (neutralise the gate → the same stale plan advances). Second,
an inadequate/legacy plan is treated absent → refuse.

Real ``git init`` under ``tmp_path`` (mirrors ``test_branch_currency``) drives the
stale-on-a-seam path deterministically. Nothing here patches a setting — the gate has
no off switch, which is itself what ``test_stale_on_a_seam_is_refused_with_no_setting_
to_turn_it_off`` pins.
"""

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase
from django_fsm import can_proceed

from teatree.core.gates import plan_currency_gate
from teatree.core.gates.design_critic_gate import check_design_critic
from teatree.core.gates.plan_currency_gate import check_plan_current, is_bound_to
from teatree.core.modelkit import gate_registry
from teatree.core.models import Directive, Ticket, Worktree
from teatree.core.models.errors import NoCurrentPlanError
from teatree.core.models.mechanism_sketch import MechanismSketch
from teatree.core.models.plan_adequacy import all_negated_adequacy
from teatree.core.models.plan_artifact import PlanArtifact
from teatree.core.models.trivial_plan_skip import mark_trivial_plan_skip

_SEAM = "src/seam.py"


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],  # noqa: S607 — `git` from PATH is intended; test-only helper over tmp_path repos.
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _make_remote(tmp_path: Path) -> Path:
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-b", "main")
    _git(seed, "config", "user.email", "t@e.st")  # privacy-scan:allow
    _git(seed, "config", "user.name", "Tester")
    (seed / "a.txt").write_text("base\n")
    _git(seed, "add", "a.txt")
    _git(seed, "commit", "-m", "initial")
    bare = tmp_path / "remote.git"
    _git(tmp_path, "clone", "--bare", str(seed), str(bare))
    return bare


def _clone(tmp_path: Path, bare: Path) -> Path:
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", str(bare), str(clone))
    _git(clone, "config", "user.email", "t@e.st")  # privacy-scan:allow
    _git(clone, "config", "user.name", "Tester")
    return clone


def _advance_remote(tmp_path: Path, bare: Path, *, path: str, content: str = "changed\n") -> None:
    work = tmp_path / f"advance-{Path(path).name}"
    _git(tmp_path, "clone", str(bare), str(work))
    _git(work, "config", "user.email", "t@e.st")  # privacy-scan:allow
    _git(work, "config", "user.name", "Tester")
    target = work / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    _git(work, "add", path)
    _git(work, "commit", "-m", f"remote: touch {path}")
    _git(work, "push", "origin", "main")


def _adequacy(seams: list[str]) -> dict:
    return {
        "design": {"content": "implement the change"},
        "integration_seams": {"content": seams} if seams else {"none_reason": "pure refactor"},
        "edge_cases": {"content": ["offline fetch"]},
        "test_strategy": {"content": "red-first"},
        "acceptance_criteria": {"content": ["a stale plan on a declared seam is refused"]},
    }


def _planned_ticket_with_worktree(clone: Path, *, base_sha: str, seams: list[str]) -> Ticket:
    ticket = Ticket.objects.create(overlay="acme", role=Ticket.Role.AUTHOR, state=Ticket.State.PLAN_RECORDED)
    Worktree.objects.create(
        ticket=ticket,
        repo_path=str(clone),
        branch="feature",
        extra={"worktree_path": str(clone)},
    )
    PlanArtifact.objects.create(
        ticket=ticket,
        plan_text="real plan",
        recorded_by="t3:planner",
        base_sha=base_sha,
        adequacy=_adequacy(seams),
    )
    return ticket


class TestIsBoundTo(TestCase):
    def test_exact_match_is_bound(self) -> None:
        artifact = PlanArtifact(base_sha="a" * 40)
        assert is_bound_to(artifact, "a" * 40) is True

    def test_case_insensitive(self) -> None:
        artifact = PlanArtifact(base_sha="A" * 40)
        assert is_bound_to(artifact, "a" * 40) is True

    def test_blank_never_matches(self) -> None:
        assert is_bound_to(PlanArtifact(base_sha=""), "a" * 40) is False
        assert is_bound_to(PlanArtifact(base_sha="a" * 40), "") is False


class TestCheckPlanCurrent(TestCase):
    def test_inadequate_legacy_plan_is_refused(self) -> None:
        ticket = Ticket.objects.create(overlay="acme", role=Ticket.Role.AUTHOR, state=Ticket.State.PLAN_RECORDED)
        PlanArtifact.objects.create(ticket=ticket, plan_text="p", recorded_by="op")  # blank sha, empty adequacy
        with pytest.raises(NoCurrentPlanError, match="not adequate"):
            check_plan_current(ticket)

    def test_no_plan_at_all_passes_absence_is_the_plan_first_gates_job(self) -> None:
        ticket = Ticket.objects.create(overlay="acme", role=Ticket.Role.AUTHOR, state=Ticket.State.PLAN_RECORDED)
        assert check_plan_current(ticket) is True

    def test_trivial_skip_marker_passes(self) -> None:
        ticket = Ticket.objects.create(overlay="acme", role=Ticket.Role.AUTHOR, state=Ticket.State.PLAN_RECORDED)
        mark_trivial_plan_skip(ticket, reason="typo fix", by="op")
        ticket.save()
        assert check_plan_current(ticket) is True

    def test_no_worktree_fails_open(self) -> None:
        ticket = Ticket.objects.create(overlay="acme", role=Ticket.Role.AUTHOR, state=Ticket.State.PLAN_RECORDED)
        PlanArtifact.objects.create(
            ticket=ticket, plan_text="p", recorded_by="op", base_sha="a" * 40, adequacy=_adequacy([_SEAM])
        )
        assert check_plan_current(ticket) is True  # no materialised worktree → undeterminable → open


class TestCheckPlanCurrentGit(TestCase):
    """The deterministic git-backed currency proofs (real repos under tmp_path)."""

    def setUp(self) -> None:
        self._tmp = Path(__import__("tempfile").mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self._tmp, ignore_errors=True))
        self.bare = _make_remote(self._tmp)
        self.clone = _clone(self._tmp, self.bare)
        self.base_sha = _git(self.clone, "rev-parse", "HEAD")

    def test_current_plan_bound_to_head_passes(self) -> None:
        ticket = _planned_ticket_with_worktree(self.clone, base_sha=self.base_sha, seams=[_SEAM])
        assert check_plan_current(ticket) is True  # base == live HEAD → bound

    def test_stale_base_touching_a_declared_seam_is_refused(self) -> None:
        """ANTI-VACUITY PROOF b: HEAD moved off base AND touched a declared seam → ABSENT."""
        ticket = _planned_ticket_with_worktree(self.clone, base_sha=self.base_sha, seams=[_SEAM])
        _advance_remote(self._tmp, self.bare, path=_SEAM)
        with pytest.raises(NoCurrentPlanError, match="STALE"):
            check_plan_current(ticket)

    def test_recode_guard_reads_no_remote_while_has_current_plan_reads_the_moved_base(self) -> None:
        ticket = _planned_ticket_with_worktree(self.clone, base_sha=self.base_sha, seams=[_SEAM])
        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.TESTED)
        ticket.refresh_from_db()
        assert ticket.has_current_plan()
        _advance_remote(self._tmp, self.bare, path=_SEAM)

        with patch.object(plan_currency_gate, "fetch_target_head", side_effect=AssertionError("fetched")):
            assert can_proceed(ticket.recode)
            assert can_proceed(ticket.rework)

        assert not ticket.has_current_plan()

    def test_base_moved_but_not_on_a_seam_passes(self) -> None:
        ticket = _planned_ticket_with_worktree(self.clone, base_sha=self.base_sha, seams=[_SEAM])
        _advance_remote(self._tmp, self.bare, path="src/unrelated.py")
        assert check_plan_current(ticket) is True  # moved, but no declared seam touched

    def test_stale_on_a_seam_is_refused_with_no_setting_to_turn_it_off(self) -> None:
        """Nothing is patched here — the config escape that made this opt-in is gone."""
        ticket = _planned_ticket_with_worktree(self.clone, base_sha=self.base_sha, seams=[_SEAM])
        _advance_remote(self._tmp, self.bare, path=_SEAM)
        with pytest.raises(NoCurrentPlanError, match="STALE"):
            check_plan_current(ticket)


class TestFsmIntegration(TestCase):
    """code() / schedule_coding refuse a stale plan; the gate is proven load-bearing."""

    def setUp(self) -> None:
        self._tmp = Path(__import__("tempfile").mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self._tmp, ignore_errors=True))
        self.bare = _make_remote(self._tmp)
        self.clone = _clone(self._tmp, self.bare)
        self.base_sha = _git(self.clone, "rev-parse", "HEAD")
        self.ticket = _planned_ticket_with_worktree(self.clone, base_sha=self.base_sha, seams=[_SEAM])
        _advance_remote(self._tmp, self.bare, path=_SEAM)  # make the plan stale on a seam

    def test_code_refused_when_stale(self) -> None:
        with pytest.raises(NoCurrentPlanError):
            self.ticket.code()
        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.PLAN_RECORDED  # did NOT advance

    def test_schedule_coding_refused_when_stale(self) -> None:
        with pytest.raises(NoCurrentPlanError):
            self.ticket.schedule_coding()

    def test_gate_is_load_bearing(self) -> None:
        """Neutralise the gate → the SAME stale plan advances PLAN_RECORDED → CODED."""
        neutralised = {**gate_registry._REGISTRY, ("gate", "plan_currency"): lambda _t: True}
        with (
            patch.object(gate_registry, "_REGISTRY", neutralised),
            self.captureOnCommitCallbacks(execute=False),
        ):
            self.ticket.code()
            self.ticket.save()
        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.CODED


_CORE_CHOKEPOINT = "src/teatree/core/gates/pr_budget_gate.py::check_pr_budget"


def _sketch() -> MechanismSketch:
    return MechanismSketch(
        kind="setting_policy_gate",
        setting_key="review_auto_daily_cap",
        setting_type="int",
        neutral_default=0,
        policy_chokepoint=_CORE_CHOKEPOINT,
        activation_scope="example-overlay",
        activation_value=1,
        rejected_alternatives=("an overlay-local hook — a second overlay wanting max 2 needs new code",),
    )


def _placement(**overrides: object) -> dict:
    section = {
        "setting_key": "review_auto_daily_cap",
        "neutral_default": 0,
        "policy_chokepoint": _CORE_CHOKEPOINT,
        "activation_scope": "example-overlay",
        "activation_value": 1,
        "rejected_alternatives": ["an overlay-local hook — a second overlay wanting max 2 needs new code"],
    }
    section.update(overrides)
    return section


def _directive_manifest(section: dict | None) -> dict:
    manifest = _adequacy([_CORE_CHOKEPOINT.split("::", maxsplit=1)[0]])
    if section is not None:
        manifest["mechanism_placement"] = section
    return manifest


def _directive_ticket(*, placement: dict | None) -> Ticket:
    """A PLAN_RECORDED directive-implementation ticket (no worktree → staleness fails open) + a linked sketch."""
    ticket = Ticket.objects.create(overlay="acme", role=Ticket.Role.AUTHOR, state=Ticket.State.PLAN_RECORDED)
    directive = Directive.objects.capture("max 1 open PR per repo per ticket", source=Directive.Source.CLI)
    directive.mechanism_sketch = _sketch().to_dict()
    directive.ticket = ticket
    directive.save(update_fields=["mechanism_sketch", "ticket"])
    PlanArtifact.objects.create(
        ticket=ticket,
        plan_text="real plan",
        recorded_by="t3:planner",
        base_sha="a" * 40,
        adequacy=_directive_manifest(placement),
    )
    return ticket


class TestMechanismPlacement(TestCase):
    """The directive-scoped 5th section blocks coder dispatch on a hack-shaped plan."""

    def test_a_conforming_directive_plan_passes(self) -> None:
        ticket = _directive_ticket(placement=_placement())
        assert check_plan_current(ticket) is True

    def test_an_overlay_chokepoint_plan_blocks_coder_dispatch(self) -> None:
        # Anti-vacuity (a): a directive plan whose chokepoint is an overlay-package one-off → REFUSED.
        ticket = _directive_ticket(placement=_placement(policy_chokepoint="src/teatree/overlays/acme/hook.py::cap"))
        with pytest.raises(NoCurrentPlanError, match="not a core seam"):
            check_plan_current(ticket)

    def test_a_missing_mechanism_placement_blocks(self) -> None:
        ticket = _directive_ticket(placement=None)
        with pytest.raises(NoCurrentPlanError, match="mechanism_placement"):
            check_plan_current(ticket)

    def test_an_ordinary_ticket_is_unaffected(self) -> None:
        # No linked directive → the mechanism check is a no-op (only the base 4-section gate applies).
        ticket = Ticket.objects.create(overlay="acme", role=Ticket.Role.AUTHOR, state=Ticket.State.PLAN_RECORDED)
        PlanArtifact.objects.create(
            ticket=ticket, plan_text="p", recorded_by="op", base_sha="a" * 40, adequacy=_adequacy([])
        )
        assert check_plan_current(ticket) is True

    def test_gate_is_load_bearing_the_hack_dispatches_without_it(self) -> None:
        # Neutralise mechanism_conforms → the SAME overlay-chokepoint plan passes.
        ticket = _directive_ticket(placement=_placement(policy_chokepoint="src/teatree/overlays/acme/hook.py::cap"))
        with patch.object(plan_currency_gate, "mechanism_conforms", return_value=None):
            assert check_plan_current(ticket) is True

    def test_a_directive_not_yet_interpreted_fails_open(self) -> None:
        ticket = Ticket.objects.create(overlay="acme", role=Ticket.Role.AUTHOR, state=Ticket.State.PLAN_RECORDED)
        directive = Directive.objects.capture("no sketch yet", source=Directive.Source.CLI)
        directive.ticket = ticket
        directive.save(update_fields=["ticket"])  # sketch is None
        PlanArtifact.objects.create(
            ticket=ticket, plan_text="p", recorded_by="op", base_sha="a" * 40, adequacy=_adequacy([])
        )
        assert check_plan_current(ticket) is True  # no ratified sketch → nothing to conform to → open


class TestMechanismPlacementNeverLockout(TestCase):
    def test_a_plan_bypass_manifest_waives(self) -> None:
        # The audited plan-bypass escape (all-reasoned-negative manifest) works on a directive
        # ticket too — a no_seams plan has no mechanism to conform to.
        ticket = _directive_ticket(placement=None)
        artifact = PlanArtifact.objects.filter(ticket=ticket).first()
        assert artifact is not None
        artifact.adequacy = dict(all_negated_adequacy("audited plan-bypass"))
        artifact.save(update_fields=["adequacy"])
        assert check_plan_current(ticket) is True

    def test_a_section_none_reason_does_not_launder_a_hack(self) -> None:
        # F2: a section-level none_reason is contradictory once a sketch is ratified — it must
        # NOT waive the deterministic teeth. The kill-switch and plan-bypass remain the escapes.
        ticket = _directive_ticket(
            placement={"none_reason": "config only", "policy_chokepoint": "src/teatree/overlays/acme/hook.py::cap"}
        )
        with pytest.raises(NoCurrentPlanError):
            check_plan_current(ticket)


class TestMechanismPlacementFsmIntegration(TestCase):
    """code() / schedule_coding refuse a directive ticket whose plan is a hack (coder never dispatched)."""

    def _hack_ticket(self) -> Ticket:
        return _directive_ticket(placement=_placement(policy_chokepoint="src/teatree/overlays/acme/hook.py::cap"))

    def test_code_refused_on_a_hack_plan(self) -> None:
        ticket = self._hack_ticket()
        with pytest.raises(NoCurrentPlanError, match="not a core seam"):
            ticket.code()
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.PLAN_RECORDED  # did NOT advance to CODED

    def test_schedule_coding_refused_on_a_hack_plan(self) -> None:
        ticket = self._hack_ticket()
        with pytest.raises(NoCurrentPlanError):
            ticket.schedule_coding()


class TestRegistration(TestCase):
    def test_plan_currency_gate_is_registered(self) -> None:
        assert gate_registry.get_gate("plan_currency") is check_plan_current

    def test_design_critic_gate_is_registered(self) -> None:
        assert gate_registry.get_gate("design_critic") is check_design_critic
