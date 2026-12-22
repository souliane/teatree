"""A colleague-facing scanner is selected only when the active preset allows the action it declares.

Refused at SELECTION, never at the post: running work and discarding its output at the egress
gate is the shape already paid for. Each ``afk`` assertion carries its own
control on the SAME backend under ``present``, so "nothing is selected" cannot pass it.
"""

from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import django.test

from teatree.core.colleague_actions import colleague_action
from teatree.core.models import Loop, Mode, ModeOverride
from teatree.loop import colleague_selection
from teatree.loop.domain_jobs import jobs_for_domain
from teatree.loop.job_identity import Domain
from teatree.loop.scanners.askuserquestion_reply import AskUserQuestionReplyScanner
from teatree.loop.scanners.pr_approvals import PrApprovalScanner
from teatree.loop.scanners.red_card import RedCardScanner

if TYPE_CHECKING:
    from teatree.core.backend_factory import OverlayBackends


def _backend() -> "OverlayBackends":
    """A stub overlay backend carrying both a code host and messaging."""
    backend = MagicMock()
    backend.name = "t3-teatree"
    backend.overlay = MagicMock()
    backend.overlay.get_followup_repos.return_value = ["souliane/teatree"]
    backend.overlay.config.get_github_token.return_value = ""
    backend.hosts = (MagicMock(),)
    return backend


AFK_ALLOWED = ["review_request_post", "review_request_resume_post", "merge_reaction", "own_mr_replies"]


@django.test.override_settings(USE_TZ=True)
class TestThePresetSelectsAllowedColleagueWork(django.test.TestCase):
    def setUp(self) -> None:
        loops = list(Loop.objects.values_list("name", flat=True))
        for name, allowed in (("afk", AFK_ALLOWED), ("present", ["*"])):
            Mode.objects.update_or_create(
                name=name, defaults={"entries": dict.fromkeys(loops, True), "allowed_actions": allowed}
            )

    def _scanner_names(self, domain: Domain, posture: str) -> set[str]:
        ModeOverride.objects.set_override(posture, reason="test posture")
        backend = _backend()
        return {job.scanner.name for job in jobs_for_domain(domain, backend, all_backends=(backend,))}

    def test_the_colleague_review_arm_is_selected_present_and_not_afk(self) -> None:
        present = self._scanner_names(Domain.REVIEW, "present")
        afk = self._scanner_names(Domain.REVIEW, "afk")

        assert "reviewer_prs" in present, present
        assert "reviewer_prs" not in afk, afk

    def test_the_review_done_ack_is_selected_present_and_not_afk(self) -> None:
        assert "review_done_ack" in self._scanner_names(Domain.REVIEW, "present")
        assert "review_done_ack" not in self._scanner_names(Domain.REVIEW, "afk")

    def test_the_self_review_arm_follows_own_mr_replies(self) -> None:
        ModeOverride.objects.set_override("present", reason="test posture")
        backend = _backend()
        present = jobs_for_domain(Domain.REVIEW, backend, all_backends=(backend,))
        self_review = {job.scanner.name for job in present if type(job.scanner).colleague_action == "own_mr_replies"}
        assert self_review, "the control selected no self-review scanner"

        Mode.objects.filter(name="afk").update(allowed_actions=["review_request_post"])

        assert not self_review & self._scanner_names(Domain.REVIEW, "afk")

    def test_the_own_pr_arm_survives_afk(self) -> None:
        assert self._scanner_names(Domain.REVIEW, "afk"), "afk selected no review work at all"

    def test_the_review_request_sender_and_update_run_under_afk(self) -> None:
        afk = self._scanner_names(Domain.FOLLOWUP, "afk")

        assert {"review_request_send", "review_request_resume"} <= afk, afk

    def test_the_merge_reaction_on_colleague_review_requests_is_selected_present_and_not_afk(self) -> None:
        assert "review_request_merge_react" in self._scanner_names(Domain.FOLLOWUP, "present")
        assert "review_request_merge_react" not in self._scanner_names(Domain.FOLLOWUP, "afk")

    def test_the_review_nag_is_selected_present_and_not_afk(self) -> None:
        assert "review_nag" in self._scanner_names(Domain.FOLLOWUP, "present")
        assert "review_nag" not in self._scanner_names(Domain.FOLLOWUP, "afk")

    def test_allowing_the_nag_on_afk_selects_it_without_a_code_change(self) -> None:
        Mode.objects.filter(name="afk").update(allowed_actions=[*AFK_ALLOWED, "review_nag_post"])

        assert "review_nag" in self._scanner_names(Domain.FOLLOWUP, "afk")

    def test_holding_the_review_request_on_afk_drops_the_sender(self) -> None:
        Mode.objects.filter(name="afk").update(allowed_actions=["review_request_resume_post"])

        assert "review_request_send" not in self._scanner_names(Domain.FOLLOWUP, "afk")
        assert "review_request_send" in self._scanner_names(Domain.FOLLOWUP, "present")


@django.test.override_settings(USE_TZ=True)
class TestEveryColleagueFacingScannerDeclaresItsAction(django.test.TestCase):
    def test_every_scanner_the_review_and_followup_loops_build_declares_its_action(self) -> None:
        loops = list(Loop.objects.values_list("name", flat=True))
        Mode.objects.update_or_create(
            name="present", defaults={"entries": dict.fromkeys(loops, True), "allowed_actions": ["*"]}
        )
        ModeOverride.objects.set_override("present", reason="test posture")
        backend = _backend()

        built = [
            job.scanner
            for domain in (Domain.FOLLOWUP, Domain.REVIEW)
            for job in jobs_for_domain(domain, backend, all_backends=(backend,))
        ]

        assert {"reviewer_prs", "review_nag", "review_done_ack"} <= {s.name for s in built}
        undeclared = {
            scanner.name
            for scanner in built
            if not hasattr(type(scanner), "colleague_action")
            or (type(scanner).colleague_action is not None and colleague_action(type(scanner).colleague_action) is None)
        }
        assert not undeclared, undeclared

    def test_the_inbound_scanners_that_react_declare_their_action(self) -> None:
        assert PrApprovalScanner.colleague_action == "merge_reaction"
        assert RedCardScanner.colleague_action is None
        assert AskUserQuestionReplyScanner.colleague_action is None

    def test_a_scanner_that_declares_nothing_is_held_outside_present(self) -> None:
        class Undeclared:
            name = "undeclared"

        assert colleague_selection.declared_colleague_action(Undeclared()) == "*"
