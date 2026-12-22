import logging
from collections.abc import Iterator
from contextlib import suppress
from unittest.mock import Mock, patch

import pytest
from django.db import DatabaseError
from django.test import TestCase
from django_fsm.signals import post_transition

from teatree.approvals.self_maintained import SELF_MAINTAINED_REPOS, approving_as_operator, is_self_maintained
from teatree.backends.gitlab.api import GitLabAPI
from teatree.backends.gitlab.client import GitLabCodeHost
from teatree.cli.review.on_behalf import check_on_behalf
from teatree.core.mode_resolution import resolve_active_mode
from teatree.core.models import ConfigSetting, Mode, ModeOverride, OnBehalfApproval, PullRequest, Ticket
from teatree.core.on_behalf_gate_recorded import OnBehalfPostBlockedError, on_behalf_block_message
from teatree.core.reaction_dispatch import ReactionPublisher, get_reaction_publisher, register_reaction_publisher
from teatree.core.review.nit_lane import WITHHELD, NitLaneError, nit_point_marker, resolve_fixed_nit_threads, track_nits
from teatree.merge_gates.stray_nits import stray_nit_threads
from teatree.on_behalf_gate import OnBehalfContext
from teatree.seam_default.credentials import FACTORY_OVERLAY
from tests._forge_write_kit import BOT, HEAD_SHA, MR_IID, PATH, PROJECT_ID, TOKEN, FakeReviewedMergeRequest, web_url
from tests._second_opinion_kit import second_opinion_allows
from tests.teatree_backends.test_forge_writes_guard_nit_lane import DIFF, TWO_POINTS
from tests.teatree_forge_writes.test_forge_writes_guard import GuardCase

_FACTORY = "example-group/tooling/example-factory"
_BILLINGAPI = "example-group/tooling/billingapi"
_PRODUCT = "example-group/example-product"
_OTHER = "group/maintained-alone"
_BLOCKED = "blocked by the active posture"


def _posture(name: str, egress: str) -> None:
    allowed: list[str] = [] if egress == "forbid" else ["*"]
    Mode.objects.update_or_create(name=name, defaults={"entries": {}, "allowed_actions": allowed})
    ModeOverride.objects.set_override(name, reason="the posture this test exercises")


def _list(value: object) -> None:
    ConfigSetting.objects.set_value("overlays", {FACTORY_OVERLAY: {SELF_MAINTAINED_REPOS: value}})


def _approve(repo: str) -> str:
    return check_on_behalf(repo, 593, "approve")


def _operator_approve(repo: str) -> str:
    with approving_as_operator(repo):
        return _approve(repo)


class TestTheListNeverLiftsAnAfkPostureForTheOperatorsApprovalOnAnotherRepo(TestCase):
    def setUp(self) -> None:
        _posture("afk", "forbid")

    def test_a_listed_repo_outside_the_factorys_own_two_stays_blocked(self) -> None:
        _list([_OTHER, _PRODUCT, _FACTORY])

        assert _BLOCKED in _operator_approve(_OTHER)
        assert _BLOCKED in _operator_approve(_PRODUCT)
        assert _operator_approve(_FACTORY) == ""

    def test_an_empty_or_absent_list_blocks_every_repo_but_the_factorys_own_two(self) -> None:
        for value in ([], None):
            with self.subTest(value=value):
                ConfigSetting.objects.set_value(
                    "overlays", {FACTORY_OVERLAY: {} if value is None else {SELF_MAINTAINED_REPOS: value}}
                )
                assert _BLOCKED in _operator_approve(_OTHER)
                assert _BLOCKED in _operator_approve(_PRODUCT)

    def test_a_list_with_any_malformed_member_blocks_every_other_repo_and_says_so(self) -> None:
        for value in ("example-factory", _FACTORY, ["example-factory"], [_FACTORY, 5], [_FACTORY, ""], {"x": _FACTORY}):
            with self.subTest(value=value), self.assertLogs("teatree.approvals.self_maintained", logging.ERROR):
                _list(value)
                assert not is_self_maintained(_FACTORY)
                assert _BLOCKED in _operator_approve(_OTHER)

    def test_a_target_that_is_not_a_project_path_is_blocked_even_when_its_repo_is_listed(self) -> None:
        _list([_FACTORY])

        for target in ("", "example-factory", f"https://gitlab.com/{_FACTORY}/-/merge_requests/593", f"{_FACTORY}!593"):
            with self.subTest(target=target), approving_as_operator(target):
                assert _BLOCKED in on_behalf_block_message(target, "approve", context=OnBehalfContext(target=target))

    def test_an_unreadable_registry_blocks_a_listed_repo(self) -> None:
        _list([_OTHER])

        with (
            patch.object(ConfigSetting.objects, "get_effective", side_effect=DatabaseError("down")),
            self.assertLogs("teatree.seam_default.registry", logging.ERROR),
        ):
            assert not is_self_maintained(_OTHER)
            assert _BLOCKED in _operator_approve(_OTHER)

    def test_an_unreadable_posture_blocks_a_listed_repo(self) -> None:
        _list([_FACTORY])
        ModeOverride.objects.all().delete()
        Mode.objects.all().delete()

        assert _BLOCKED in _operator_approve(_FACTORY)

    def test_an_action_that_needs_proved_authorship_still_refuses_on_a_listed_repo(self) -> None:
        _list([_FACTORY])
        context = OnBehalfContext(target=_FACTORY, own_mr=False)

        with approving_as_operator(_FACTORY):
            assert on_behalf_block_message(f"{_FACTORY}!593", "review_nag_post", context=context)

    def test_the_posture_keeps_deciding_for_a_repo_it_was_never_lifted_on(self) -> None:
        _list([_FACTORY])
        _posture("present", "allow")

        assert _approve(_PRODUCT) == ""


class TestTheFactorysOwnTwoReposAreLiftedForTheOperatorsApprovalWhateverTheListHolds(TestCase):
    """The owner's order: a factory-authored merge request is always driven to merge, so no list can stop it."""

    def setUp(self) -> None:
        _posture("afk", "forbid")

    def test_the_operator_approves_on_both_repos_with_an_empty_absent_or_malformed_list(self) -> None:
        for value in ([], None, "example-factory", [_FACTORY, 5], [_OTHER]):
            with self.subTest(value=value):
                ConfigSetting.objects.set_value(
                    "overlays", {FACTORY_OVERLAY: {} if value is None else {SELF_MAINTAINED_REPOS: value}}
                )
                for repo in (_FACTORY, _BILLINGAPI):
                    assert _operator_approve(repo) == ""

    def test_the_operator_approves_on_both_repos_while_the_registry_cannot_be_read(self) -> None:
        with patch.object(ConfigSetting.objects, "get_effective", side_effect=DatabaseError("down")):
            for repo in (_FACTORY, _BILLINGAPI):
                assert _operator_approve(repo) == ""

    def test_the_spelling_of_the_repo_does_not_matter(self) -> None:
        assert _operator_approve(_FACTORY.upper() + ".git") == ""

    def test_the_lift_is_for_the_approval_only_and_only_inside_the_operators_scope(self) -> None:
        assert _BLOCKED in _approve(_FACTORY)
        with approving_as_operator(_FACTORY):
            for action in ("post_review_nit", "resolve_review_nit", "transition_reaction:mark_delivered", "unapprove"):
                with self.subTest(action=action):
                    context = OnBehalfContext(target=_FACTORY)
                    assert _BLOCKED in on_behalf_block_message(f"{_FACTORY}!593", action, context=context)

    def test_no_other_repo_is_lifted_by_the_factorys_two(self) -> None:
        assert _BLOCKED in _operator_approve(_PRODUCT)
        assert _BLOCKED in _operator_approve(_OTHER)
        assert _BLOCKED in _operator_approve(f"{_FACTORY}-e2e")


class TestTheAfkLiftOpensOnlyForTheOperatorsApproval(TestCase):
    def setUp(self) -> None:
        _posture("afk", "forbid")
        _list([_FACTORY, _BILLINGAPI])

    def test_the_scope_opens_the_repo_it_names_and_no_other_listed_repo(self) -> None:
        with approving_as_operator(_FACTORY):
            assert _approve(_FACTORY) == ""
            assert _BLOCKED in _approve(_BILLINGAPI)

    def test_the_scope_opens_no_other_action_on_the_repo_it_names(self) -> None:
        with approving_as_operator(_FACTORY):
            for action in (
                "unapprove",
                "post_comment",
                "resolve_discussion",
                "transition_reaction:mark_delivered",
                "post_review_nit",
                "resolve_review_nit",
                "nit_follow_up_update",
                "nit_follow_up_labels",
            ):
                with self.subTest(action=action):
                    context = OnBehalfContext(target=_FACTORY)
                    assert _BLOCKED in on_behalf_block_message(f"{_FACTORY}!593", action, context=context)

    def test_the_scope_closes_when_the_step_raises(self) -> None:
        with suppress(RuntimeError), approving_as_operator(_FACTORY):
            assert _approve(_FACTORY) == ""
            raise RuntimeError

        assert _BLOCKED in _approve(_FACTORY)


@pytest.fixture
def reactions() -> Iterator[Mock]:
    previous = get_reaction_publisher()
    publisher = Mock(spec=ReactionPublisher)
    publisher.has_transition_target.return_value = True
    publisher.add_reactions_for_transition.return_value = 1
    register_reaction_publisher(publisher)
    try:
        with patch("teatree.core.signals.notify_user_on_behalf_post"):
            yield publisher
    finally:
        register_reaction_publisher(previous)


def _author_ticket(repos: tuple[str, ...], role: str = Ticket.Role.AUTHOR) -> Ticket:
    ticket = Ticket.objects.create(overlay=FACTORY_OVERLAY, role=role, state=Ticket.State.MERGED)
    for number, repo in enumerate(repos, 1):
        PullRequest.objects.create(
            ticket=ticket,
            repo=repo,
            iid=str(number),
            overlay=FACTORY_OVERLAY,
            url=f"https://gitlab.com/{repo}/-/merge_requests/{number}",
        )
    return ticket


def _delivered_reaction(ticket: Ticket) -> None:
    with TestCase.captureOnCommitCallbacks(execute=True):
        post_transition.send(
            sender=Ticket,
            instance=ticket,
            name="mark_delivered",
            source=Ticket.State.RETRO_RECORDED,
            target=Ticket.State.DELIVERED,
        )


class TestSelfMaintained:
    @pytest.mark.django_db
    @pytest.mark.parametrize("repos", [(_FACTORY,), (_BILLINGAPI,), (_FACTORY.upper() + ".git", _BILLINGAPI)])
    def test_listed_author_transitions_react_without_an_approval(self, reactions: Mock, repos: tuple[str, ...]) -> None:
        _posture("afk", "forbid")
        _list([_FACTORY, _BILLINGAPI])
        ticket = _author_ticket(repos)

        with TestCase.captureOnCommitCallbacks(execute=True):
            ticket.retrospect()
            reactions.add_reactions_for_transition.assert_not_called()
        assert ticket.state == Ticket.State.RETRO_RECORDED
        reactions.add_reactions_for_transition.assert_called_once_with(ticket, "retrospect")
        reactions.reset_mock()
        _delivered_reaction(ticket)

        reactions.add_reactions_for_transition.assert_called_once_with(ticket, "mark_delivered")
        assert not OnBehalfApproval.objects.exists()
        assert _BLOCKED in on_behalf_block_message(f"ticket:{ticket.pk}", "transition_reaction:mark_delivered")

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        ("repos", "role", "listed", "readable"),
        [
            ((_PRODUCT,), Ticket.Role.AUTHOR, [_FACTORY], True),
            ((_FACTORY,), Ticket.Role.REVIEWER, [_FACTORY], True),
            ((_FACTORY, _PRODUCT), Ticket.Role.AUTHOR, [_FACTORY], True),
            ((), Ticket.Role.AUTHOR, [_FACTORY], True),
            (("",), Ticket.Role.AUTHOR, [_FACTORY], True),
            ((_FACTORY,), Ticket.Role.AUTHOR, [_FACTORY, 5], True),
            ((_FACTORY,), Ticket.Role.AUTHOR, [_FACTORY], False),
        ],
    )
    def test_unproved_transition_reactions_stay_held(
        self,
        reactions: Mock,
        repos: tuple[str, ...],
        role: str,
        listed: object,
        *,
        readable: bool,
    ) -> None:
        _posture("afk", "forbid")
        _list(listed)
        ticket = _author_ticket(repos, role)
        if not readable:
            ModeOverride.objects.all().delete()
            Mode.objects.all().delete()
            assert resolve_active_mode().fail_open

        _delivered_reaction(ticket)

        reactions.has_transition_target.assert_called_once_with(ticket)
        reactions.add_reactions_for_transition.assert_not_called()
        assert _BLOCKED in on_behalf_block_message(f"ticket:{ticket.pk}", "transition_reaction:mark_delivered")

    @pytest.mark.django_db
    def test_transition_scope_closes_after_a_failed_publish(self, reactions: Mock) -> None:
        _posture("afk", "forbid")
        _list([_FACTORY])
        reactions.add_reactions_for_transition.side_effect = RuntimeError("publisher unavailable")
        ticket = _author_ticket((_FACTORY,))

        _delivered_reaction(ticket)

        reactions.add_reactions_for_transition.assert_called_once()
        assert _BLOCKED in on_behalf_block_message(f"ticket:{ticket.pk}", "transition_reaction:mark_delivered")


class TestAfkNitsOnSelfMaintainedRepos(GuardCase):
    fake_gitlab = FakeReviewedMergeRequest
    gitlab: FakeReviewedMergeRequest

    def setUp(self) -> None:
        super().setUp()
        self.enterContext(second_opinion_allows())
        _posture("afk", "forbid")
        _list([PATH])
        self.gitlab.diff = DIFF
        self.enterContext(patch("teatree.hooks._repo_visibility.slug_visibility", return_value=None))
        self.enterContext(patch("teatree.core.self_forge_identities.self_identity_set", return_value={BOT}))
        self.host = GitLabCodeHost(client=GitLabAPI(token=TOKEN))

    def _earlier_nit_threads(self) -> tuple[str, ...]:
        url = web_url("merge_requests", MR_IID)
        for index, point in enumerate(TWO_POINTS):
            body = f"Nit: {point.summary}\n{nit_point_marker(url, HEAD_SHA, point)}"
            note = {"id": 5000 + index, "body": body, "type": "DiffNote", "resolvable": True, "resolved": False}
            self.gitlab.threads.append(
                {"id": f"{index:040x}", "resolved": False, "notes": [note], "project_id": PROJECT_ID}
            )
        return stray_nit_threads(self.gitlab.threads)

    def test_own_nits_are_withheld_with_no_write_and_no_approval(self) -> None:
        receipt = track_nits(
            host=self.host, pr_url=web_url("merge_requests", MR_IID), head_sha=HEAD_SHA, points=TWO_POINTS
        )

        assert receipt.thread_ids == (WITHHELD, WITHHELD)
        assert self.gitlab.writes == []
        assert not OnBehalfApproval.objects.exists()

    def test_the_nit_threads_still_open_are_resolved_without_approval(self) -> None:
        threads = self._earlier_nit_threads()

        resolve_fixed_nit_threads(self.host, web_url("merge_requests", MR_IID), threads)

        assert len(threads) == 2
        assert all(thread["resolved"] for thread in self.gitlab.threads)
        assert not OnBehalfApproval.objects.exists()

    def test_an_unlisted_repo_is_refused_before_any_write(self) -> None:
        _list([_FACTORY, _BILLINGAPI])
        threads = self._earlier_nit_threads()

        with pytest.raises(OnBehalfPostBlockedError):
            resolve_fixed_nit_threads(self.host, web_url("merge_requests", MR_IID), threads)

        assert self.gitlab.writes == []
        assert not any(thread["resolved"] for thread in self.gitlab.threads)

    def test_a_colleagues_merge_request_is_refused_before_any_write(self) -> None:
        self.enterContext(patch("teatree.core.self_forge_identities._configured_aliases", return_value=("owner",)))
        self.gitlab.author = "colleague"

        with pytest.raises(OnBehalfPostBlockedError):
            track_nits(host=self.host, pr_url=web_url("merge_requests", MR_IID), head_sha=HEAD_SHA, points=TWO_POINTS)

        assert self.gitlab.writes == []

    def test_unreadable_authorship_is_refused_before_any_write(self) -> None:
        self.gitlab.login = ""

        with pytest.raises(NitLaneError, match="authorship could not be confirmed"):
            track_nits(host=self.host, pr_url=web_url("merge_requests", MR_IID), head_sha=HEAD_SHA, points=TWO_POINTS)

        assert self.gitlab.writes == []
