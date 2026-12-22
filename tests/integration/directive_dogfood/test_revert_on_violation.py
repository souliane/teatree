"""Test B — keep-only-if-verified + instant rollback.

Drives the proof-case to VERIFYING, plants a real behaviour violation (two automatic
reviews holding a slot today in scope, over the cap of 1), then ticks past the horizon: the REAL probe
finds the breach, the directive parks in REVERT_PENDING, the overlay ``ConfigSetting``
is rolled back INSTANTLY (the resolver reads the neutral default again), and the
human-consumed revert drives it to terminal REVERTED. The ``acceptance_reader`` is
the one injected seam — the real acceptance subprocess is Test A's job, run once.
"""

from datetime import timedelta

from django.test import TestCase

from teatree.core.models import ConfigSetting, Session, Task, Ticket
from teatree.core.models.directive import Directive
from teatree.core.models.ticket_review_admission import AUTOMATIC, ORIGIN_KEY, SLOT_DAY_KEY, _owner_today
from teatree.loops.directive_loop.revert import resolve_revert
from teatree.loops.directive_loop.verify import VerifySeams
from tests.integration.directive_dogfood.exemplar import SCOPE, SETTING_KEY, drive_activation_only_to_verifying, tick

_SKIP_ACCEPTANCE = VerifySeams(acceptance_reader=lambda _d: True)


class TestRevertOnViolation(TestCase):
    def test_probe_violation_reverts_and_rolls_back_instantly(self) -> None:
        directive = drive_activation_only_to_verifying()
        assert directive.state == Directive.State.VERIFYING
        # The activation wrote the explicit override row (value 1) — anti-vacuous vs the
        # shipped default: a no-op activation would leave no row, not an equal effective value.
        assert ConfigSetting.objects.get_effective(SETTING_KEY, scope=SCOPE) == 1

        # Plant the breach: two automatic reviews hold a slot today in scope — over the cap of 1.
        for number in (1, 2):
            held = Ticket.objects.create(
                overlay=SCOPE,
                issue_url=f"https://gitlab.example/acme/repo-x/-/merge_requests/{number}",
                role=Ticket.Role.REVIEWER,
                extra={ORIGIN_KEY: AUTOMATIC, SLOT_DAY_KEY: _owner_today().isoformat()},
            )
            Task.objects.create(ticket=held, session=Session.objects.create(ticket=held), phase="reviewing")

        past_horizon = directive.verify_started_at + timedelta(days=8)
        assert tick(now=past_horizon, verify_seams=_SKIP_ACCEPTANCE).action == "revert_pending"
        directive.refresh_from_db()
        assert directive.state == Directive.State.REVERT_PENDING
        assert "2 automatic reviews" in directive.decision_reason
        assert "cap 1" in directive.decision_reason
        # Instant rollback: the ConfigSetting override row is gone, so the resolver falls back
        # to the shipped default — asserting the row's absence is anti-vacuous vs that default.
        assert ConfigSetting.objects.get_effective(SETTING_KEY, scope=SCOPE) is None

        # The revert is human-ratified: the next tick asks, then the operator close-out
        # (`t3 directive resolve-revert`) consumes the question and reaches terminal REVERTED.
        assert tick(now=past_horizon).action == "revert_asked"
        directive.refresh_from_db()
        resolve_revert(directive)
        assert Directive.objects.get(pk=directive.pk).state == Directive.State.REVERTED
        assert ConfigSetting.objects.get_effective(SETTING_KEY, scope=SCOPE) is None
