"""Each preset's ``allowed_actions`` alone decides which colleague-facing actions go out."""

from unittest.mock import patch

import django.test
import pytest
from django.core.exceptions import ValidationError

from teatree.core.colleague_actions import (
    ALL_ACTIONS,
    COLLEAGUE_ACTIONS,
    OWN_MR_ACTIONS,
    colleague_action,
    held_action_names,
    preset_action_name,
    unknown_action_names,
)
from teatree.core.mode_resolution import (
    ResolvedMode,
    colleague_action_allowed,
    owner_voice_forbidden,
    unattended_action_held,
)
from teatree.core.models import Mode, ModeOverride
from teatree.core.on_behalf_gate_recorded import resolve_posture_verdict
from teatree.loops.preset_seed import seed_default_presets_and_schedules
from teatree.loops.seed import DEFAULT_LOOPS
from teatree.on_behalf_gate import OnBehalfContext, OnBehalfVerdict

AFK_ALLOWED = (
    "review_request_post",
    "review_request_resume_post",
    "merge_reaction",
    "own_mr_replies",
    "ticket_note",
    "post_evidence",
    "own_mr_merge",
    "review_done_reaction",
)
AFK_HELD = ("review_nag_post", "colleague_pr_review", "ticket_relabel", "notion_write")


def _pin(name: str) -> None:
    seed_default_presets_and_schedules()
    ModeOverride.objects.set_override(name, reason=f"pinning {name!r} for this test")


class TestTheRegistry:
    def test_every_action_names_a_shipped_loop(self) -> None:
        loops = {spec.name for spec in DEFAULT_LOOPS}

        assert {action.loop for action in COLLEAGUE_ACTIONS} <= loops

    def test_the_names_are_unique_and_the_afk_split_covers_them_all(self) -> None:
        names = [action.name for action in COLLEAGUE_ACTIONS]

        assert len(names) == len(set(names))
        assert set(names) == set(AFK_ALLOWED) | set(AFK_HELD)

    def test_unknown_names_are_reported_and_the_wildcard_is_not(self) -> None:
        assert unknown_action_names(["*", "review_nag_post", "post_everything"]) == ["post_everything"]

    def test_an_author_side_action_on_a_proved_own_mr_is_own_mr_replies(self) -> None:
        assert preset_action_name("post_review_nit", own_mr=True) == "own_mr_replies"
        assert preset_action_name("reply_to_discussion", own_mr=True) == "own_mr_replies"

    def test_the_review_of_a_colleagues_mr_decides_under_colleague_pr_review(self) -> None:
        for action in ("post_comment", "post_review_findings"):
            assert preset_action_name(action, own_mr=False) == "colleague_pr_review", action
        assert preset_action_name("broadcast_outcome_reaction:tada", own_mr=None) == "colleague_pr_review"

    def test_a_review_done_reaction_placed_or_taken_back_decides_under_its_own_name(self) -> None:
        for action in ("review_done_reaction:eyes", "review_done_reaction:question:removed"):
            for own_mr in (True, False, None):
                assert preset_action_name(action, own_mr=own_mr) == "review_done_reaction", (action, own_mr)

    def test_taking_the_check_back_decides_under_the_same_name_as_placing_it(self) -> None:
        placed = preset_action_name("broadcast_outcome_reaction:white_check_mark", own_mr=None)

        assert preset_action_name("broadcast_outcome_reaction:white_check_mark:removed", own_mr=None) == placed

    def test_the_check_on_our_own_review_request_is_the_merge_reaction_placed_or_taken_back(self) -> None:
        for action in (
            "broadcast_outcome_reaction:white_check_mark",
            "broadcast_outcome_reaction:white_check_mark:removed",
        ):
            assert preset_action_name(action, own_mr=True) == "merge_reaction", action

    def test_a_state_reaction_on_our_own_ticket_is_the_merge_reaction(self) -> None:
        assert preset_action_name("transition_reaction:mark_merged", own_mr=True) == "merge_reaction"

    def test_a_state_reaction_on_a_reviewer_ticket_is_colleague_review(self) -> None:
        assert preset_action_name("transition_reaction:start_review", own_mr=False) == "colleague_pr_review"

    def test_a_comment_on_a_proved_own_mr_stays_an_own_reply(self) -> None:
        assert preset_action_name("post_comment", own_mr=True) == "own_mr_replies"

    def test_the_same_action_on_an_unproved_mr_is_colleague_review(self) -> None:
        for action in ("post_review_nit", "resolve_review_nit", "nit_follow_up_update", "reply_to_discussion"):
            assert preset_action_name(action, own_mr=False) == "colleague_pr_review", action
            assert preset_action_name(action, own_mr=None) == "colleague_pr_review", action
        assert colleague_action("post_review_nit") is None

    def test_an_unrelated_unregistered_action_keeps_its_own_name(self) -> None:
        assert preset_action_name("approve", own_mr=False) == "approve"


@django.test.override_settings(USE_TZ=True, TIME_ZONE="UTC")
class TestTheShippedPresets(django.test.TestCase):
    def test_afk_allows_its_eight_actions(self) -> None:
        _pin("afk")

        assert {name: colleague_action_allowed(name) for name in AFK_ALLOWED} == dict.fromkeys(AFK_ALLOWED, True)

    def test_afk_holds_the_other_four(self) -> None:
        _pin("afk")

        assert {name: colleague_action_allowed(name) for name in AFK_HELD} == dict.fromkeys(AFK_HELD, False)
        assert held_action_names(Mode.objects.get(name="afk").allowed_actions) == list(AFK_HELD)

    def test_present_allows_every_registered_action(self) -> None:
        _pin("present")

        assert all(colleague_action_allowed(action.name) for action in COLLEAGUE_ACTIONS)

    def test_token_outage_and_off_allow_none(self) -> None:
        for name in ("token-outage", "off"):
            _pin(name)

            assert not any(colleague_action_allowed(action.name) for action in COLLEAGUE_ACTIONS), name

    def test_maintenance_allows_only_the_follow_up_and_shipping_of_our_own_merge_requests(self) -> None:
        _pin("maintenance")

        allowed = {action.name for action in COLLEAGUE_ACTIONS if colleague_action_allowed(action.name)}
        assert allowed == OWN_MR_ACTIONS

    def test_changing_the_list_changes_the_answer(self) -> None:
        _pin("afk")
        afk = Mode.objects.get(name="afk")
        afk.allowed_actions = [*afk.allowed_actions, "review_nag_post"]
        afk.save()

        assert colleague_action_allowed("review_nag_post") is True


@django.test.override_settings(USE_TZ=True, TIME_ZONE="UTC")
class TestPostsInTheOwnersName(django.test.TestCase):
    def test_afk_holds_an_unlisted_action_at_the_on_behalf_gate(self) -> None:
        _pin("afk")

        assert owner_voice_forbidden() is True
        assert resolve_posture_verdict("approve") is OnBehalfVerdict.BLOCK

    def test_afk_lets_a_listed_action_through_the_on_behalf_gate(self) -> None:
        _pin("afk")
        own = OnBehalfContext(own_mr=True, target="acme/alpha!7")

        assert resolve_posture_verdict("review_request_post", own) is OnBehalfVerdict.PROCEED
        assert resolve_posture_verdict("post_review_nit", own) is OnBehalfVerdict.PROCEED

    def test_afk_holds_an_author_side_action_on_an_unproved_mr(self) -> None:
        _pin("afk")

        assert resolve_posture_verdict("post_review_nit", OnBehalfContext(own_mr=False)) is OnBehalfVerdict.BLOCK

    def test_present_lets_an_unregistered_action_through(self) -> None:
        _pin("present")

        assert owner_voice_forbidden() is False
        assert resolve_posture_verdict("approve") is OnBehalfVerdict.PROCEED

    def test_colleague_review_posts_follow_colleague_pr_review(self) -> None:
        _pin("afk")
        afk = Mode.objects.get(name="afk")

        assert resolve_posture_verdict("post_comment", OnBehalfContext(own_mr=False)) is OnBehalfVerdict.BLOCK
        assert resolve_posture_verdict("post_review_nit", OnBehalfContext(own_mr=False)) is OnBehalfVerdict.BLOCK

        afk.allowed_actions = [*afk.allowed_actions, "colleague_pr_review"]
        afk.save()

        assert resolve_posture_verdict("post_comment", OnBehalfContext(own_mr=False)) is OnBehalfVerdict.PROCEED
        assert resolve_posture_verdict("post_review_nit", OnBehalfContext(own_mr=False)) is OnBehalfVerdict.PROCEED

    def test_holding_own_mr_replies_holds_the_self_review_notes(self) -> None:
        _pin("afk")
        afk = Mode.objects.get(name="afk")
        afk.allowed_actions = [name for name in afk.allowed_actions if name != "own_mr_replies"]
        afk.save()

        assert resolve_posture_verdict("post_review_nit", OnBehalfContext(own_mr=True)) is OnBehalfVerdict.BLOCK


class TestAnUnreadablePreset(django.test.TestCase):
    def _unreadable(self) -> ResolvedMode:
        return ResolvedMode(
            mode=Mode(name="present", entries={}), source="default", until=None, reason="unreadable", fail_open=True
        )

    def test_selection_still_selects_the_factorys_own_work(self) -> None:
        with patch("teatree.core.mode_resolution.resolve_active_mode", return_value=self._unreadable()):
            assert colleague_action_allowed("review_request_post") is True

    def test_a_post_in_the_owners_name_is_held(self) -> None:
        with patch("teatree.core.mode_resolution.resolve_active_mode", return_value=self._unreadable()):
            assert owner_voice_forbidden() is True
            assert colleague_action_allowed("review_request_post", when_unreadable=False) is False


@django.test.override_settings(USE_TZ=True, TIME_ZONE="UTC")
class TestUnattendedRuns(django.test.TestCase):
    def test_an_unattended_run_is_held_from_an_unlisted_action(self) -> None:
        _pin("afk")
        with patch("teatree.core.mode_resolution.is_unattended_unauthorized_write", return_value=True):
            assert unattended_action_held("notion_write") is True
            assert unattended_action_held("ticket_note") is False

    def test_an_interactive_session_is_never_held(self) -> None:
        _pin("afk")
        with patch("teatree.core.mode_resolution.is_unattended_unauthorized_write", return_value=False):
            assert unattended_action_held("notion_write") is False


class TestTheAllowListColumn(django.test.TestCase):
    def test_an_unknown_name_is_refused(self) -> None:
        with pytest.raises(ValidationError, match="post_everything"):
            Mode(name="custom", entries={}, allowed_actions=["post_everything"]).full_clean()

    def test_a_non_list_is_refused(self) -> None:
        with pytest.raises(ValidationError, match="list of action names"):
            Mode(name="custom", entries={}, allowed_actions="*").full_clean()

    def test_the_wildcard_allows_an_unregistered_action_and_a_list_does_not(self) -> None:
        assert Mode(name="a", allowed_actions=[ALL_ACTIONS]).allows("approve") is True
        assert Mode(name="b", allowed_actions=["review_request_post"]).allows("approve") is False
