"""The on-behalf pre-gate: action carve-outs, and the posture that decides the rest.

``Mode.allowed_actions`` is the only control over colleague-visible output, so the verdict for
an action the carve-outs do not answer is the PRESET's call — passed in as *action_held*
because this module is the config-only leaf every layer may import. The ORM-side resolution
(the per-action read, ``own_mr_replies`` and the fail-closed read of an unreadable preset) is
owned by ``tests/teatree_core/test_colleague_actions.py``.

Every case here therefore asserts BOTH polarities. The forbidding half carries the
invariant; the permitting half is what makes it falsifiable — under the retired
per-post dial a colleague-visible post BLOCKed no matter what the posture said, so a
suite that only ever asserted BLOCK could not tell the two models apart.

``get_effective_settings`` is exercised end-to-end with no mocks; the Django test DB is
the sole config tier, so the real host config never leaks in.
"""

import dataclasses

import pytest
from django.test import TestCase

from teatree.config import UserSettings
from teatree.config.known_settings import config_key_hint
from teatree.on_behalf_gate import OnBehalfContext, OnBehalfVerdict, resolve_on_behalf_verdict


def _review_request_verdict(*, action_held: bool) -> OnBehalfVerdict:
    """With proved owner authorship, so the case reaches the flag and the posture."""
    return resolve_on_behalf_verdict("review_request_post", OnBehalfContext(own_mr=True), action_held=action_held)


class _OnBehalfDbBase(TestCase):
    """Isolate the on-behalf env so the DB store is the sole config tier."""

    @pytest.fixture(autouse=True)
    def _config(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for env in ("T3_OVERLAY_NAME",):
            monkeypatch.delenv(env, raising=False)
        self.monkeypatch = monkeypatch


class TestThePostureDecidesAColleagueVisiblePost(_OnBehalfDbBase):
    def test_a_forbidding_posture_refuses_a_colleague_visible_post(self) -> None:
        assert resolve_on_behalf_verdict("post_comment", action_held=True) is OnBehalfVerdict.BLOCK

    def test_a_permitting_posture_lets_it_through(self) -> None:
        assert resolve_on_behalf_verdict("post_comment", action_held=False) is OnBehalfVerdict.PROCEED

    def test_a_draft_is_exempt_from_both_postures(self) -> None:
        """Colleague-invisible, so the AFK line has nothing to withhold — it still DMs."""
        assert resolve_on_behalf_verdict("post_draft_note", action_held=True) is OnBehalfVerdict.AUTO_DRAFT
        assert resolve_on_behalf_verdict("post_draft_note", action_held=False) is OnBehalfVerdict.AUTO_DRAFT

    def test_an_author_side_action_follows_the_preset_like_any_other(self) -> None:
        """The own-MR decision is the preset's ``own_mr_replies``, resolved before the leaf is asked."""
        own = OnBehalfContext(own_mr=True)
        assert resolve_on_behalf_verdict("post_review_nit", own, action_held=True) is OnBehalfVerdict.BLOCK
        assert resolve_on_behalf_verdict("post_review_nit", own, action_held=False) is OnBehalfVerdict.PROCEED

    def test_review_request_actions_require_proved_owner_authorship(self) -> None:
        for action in ("review_nag_post", "review_request_resume_post", "review_request_post"):
            for own_mr in (False, None):
                with self.subTest(action=action, own_mr=own_mr):
                    context = OnBehalfContext(own_mr=own_mr)
                    assert resolve_on_behalf_verdict(action, context, action_held=False) is OnBehalfVerdict.BLOCK

    def test_review_request_actions_proceed_with_proved_owner_authorship(self) -> None:
        for action in ("review_nag_post", "review_request_resume_post", "review_request_post"):
            with self.subTest(action=action):
                verdict = resolve_on_behalf_verdict(action, OnBehalfContext(own_mr=True), action_held=False)
                assert verdict is OnBehalfVerdict.PROCEED


class TestThePostureIsAlwaysStatedExplicitly(_OnBehalfDbBase):
    """Neither entry point carries a posture DEFAULT — a caller states it or gets a TypeError.

    A default is a hidden second polarity, the very thing the posture became the only
    control to remove. It would also PERMIT: an omitted argument answers "the posture
    allows this" for a caller that never asked the posture at all.
    """

    def test_the_leaf_requires_an_explicit_posture(self) -> None:
        with pytest.raises(TypeError):
            resolve_on_behalf_verdict("post_comment")  # ty: ignore[missing-argument]


class TestTheRetiredAutoActionListExemptsNothing(_OnBehalfDbBase):
    """The preset alone decides: the former per-overlay auto-action list is retired."""

    def test_an_action_the_old_list_named_follows_the_posture(self) -> None:
        assert resolve_on_behalf_verdict("post_e2e_evidence", action_held=True) is OnBehalfVerdict.BLOCK
        assert resolve_on_behalf_verdict("post_e2e_evidence", action_held=False) is OnBehalfVerdict.PROCEED

    def test_the_setting_is_retired(self) -> None:
        assert "on_behalf_auto_actions" not in {field.name for field in dataclasses.fields(UserSettings)}
        assert config_key_hint("on_behalf_auto_actions").startswith("retired")


class TestOnlyThePostureDecidesColleagueEgress(_OnBehalfDbBase):
    """Carrying the work end to end does not say "speak as the owner to a colleague".

    The posture alone decides: a forbidding one blocks and a permitting one proceeds, with no tier setting in between.
    """

    def test_a_forbidding_posture_blocks(self) -> None:
        assert resolve_on_behalf_verdict("post_comment", action_held=True) is OnBehalfVerdict.BLOCK

    def test_a_permitting_posture_proceeds(self) -> None:
        assert resolve_on_behalf_verdict("post_comment", action_held=False) is OnBehalfVerdict.PROCEED

    def test_the_autonomy_tier_setting_is_retired(self) -> None:
        assert "autonomy" not in {field.name for field in dataclasses.fields(UserSettings)}
        assert config_key_hint("autonomy").startswith("retired")
