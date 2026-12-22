from unittest.mock import Mock, patch

from django.test import TestCase
from django_fsm.signals import post_transition

from teatree.approvals.self_maintained import SELF_MAINTAINED_REPOS, approving_as_operator
from teatree.cli.review.on_behalf import check_on_behalf
from teatree.core.models import ConfigSetting, Mode, ModeOverride, PullRequest, Ticket
from teatree.core.on_behalf_gate_recorded import resolve_posture_verdict
from teatree.core.reaction_dispatch import ReactionPublisher, get_reaction_publisher, register_reaction_publisher
from teatree.on_behalf_gate import OnBehalfContext, OnBehalfVerdict
from teatree.seam_default.credentials import FACTORY_OVERLAY
from tests._h3_hook_kit import discovery_failing, without_hook

REPO = "group/maintained-alone"
OWN_REPO = "example-group/tooling/example-factory"
BLOCKED = "blocked by the active posture"


class TestSelfMaintainedRepoHooks(TestCase):
    def setUp(self) -> None:
        Mode.objects.update_or_create(name="afk", defaults={"entries": {}, "allowed_actions": []})
        ModeOverride.objects.set_override("afk", reason="the posture this test exercises")
        ConfigSetting.objects.set_value("overlays", {FACTORY_OVERLAY: {SELF_MAINTAINED_REPOS: [REPO]}})
        self.publisher = Mock(spec=ReactionPublisher)
        self.publisher.has_transition_target.return_value = True
        self.publisher.add_reactions_for_transition.return_value = 1
        previous = get_reaction_publisher()
        register_reaction_publisher(self.publisher)
        self.addCleanup(register_reaction_publisher, previous)
        self.enterContext(patch("teatree.core.signals.notify_user_on_behalf_post"))

    def approve_as_operator(self) -> str:
        with approving_as_operator(OWN_REPO):
            return check_on_behalf(OWN_REPO, 593, "approve")

    def deliver_an_author_ticket_of_the_listed_repo(self) -> None:
        ticket = Ticket.objects.create(overlay=FACTORY_OVERLAY, role=Ticket.Role.AUTHOR, state=Ticket.State.MERGED)
        PullRequest.objects.create(
            ticket=ticket,
            repo=REPO,
            iid="1",
            overlay=FACTORY_OVERLAY,
            url=f"https://gitlab.com/{REPO}/-/merge_requests/1",
        )
        with self.captureOnCommitCallbacks(execute=True):
            post_transition.send(
                sender=Ticket,
                instance=ticket,
                name="mark_delivered",
                source=Ticket.State.RETRO_RECORDED,
                target=Ticket.State.DELIVERED,
            )

    def test_the_operator_approves_on_the_factorys_own_repo_in_an_away_posture(self) -> None:
        assert self.approve_as_operator() == ""

    def test_without_the_hook_the_away_posture_blocks_the_operator_on_the_factorys_own_repo(self) -> None:
        with without_hook("owner_voice_forbidden_on"):
            assert BLOCKED in self.approve_as_operator()

    def test_an_author_transition_reacts_on_a_listed_repo_in_an_away_posture(self) -> None:
        self.deliver_an_author_ticket_of_the_listed_repo()

        self.publisher.add_reactions_for_transition.assert_called_once()

    def test_without_the_hook_the_away_posture_holds_the_transition_reaction(self) -> None:
        with without_hook("reacting_for_ticket"):
            self.deliver_an_author_ticket_of_the_listed_repo()

        self.publisher.add_reactions_for_transition.assert_not_called()

    def test_failing_overlay_discovery_leaves_the_away_posture_in_force(self) -> None:
        with approving_as_operator(OWN_REPO), discovery_failing():
            verdict = resolve_posture_verdict("approve", OnBehalfContext(target=OWN_REPO))

        assert verdict == OnBehalfVerdict.BLOCK

    def test_failing_overlay_discovery_holds_the_reaction_at_the_second_opinion_gate(self) -> None:
        Mode.objects.filter(name="afk").update(allowed_actions=["*"])

        with discovery_failing(), self.assertLogs("teatree.core.signals", "INFO") as logs:
            self.deliver_an_author_ticket_of_the_listed_repo()

        self.publisher.add_reactions_for_transition.assert_not_called()
        assert any("gated" in line and "overlay registry is unreadable" in line for line in logs.output)
