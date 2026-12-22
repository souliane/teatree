"""``manage.py loop_preset`` — create/edit/use/auto/show/list against a real DB.

Integration-first: drives the management command via ``call_command`` and asserts
the DB effect (the override row, the preset row) plus the rendered WHY output.
"""

import io
import json
from unittest.mock import patch

import django.test
import pytest
from django.core.management import call_command

from teatree.core.colleague_actions import COLLEAGUE_ACTIONS
from teatree.core.models import Loop, Mode, ModeOverride


def _run(*args: str, **kwargs: object) -> str:
    # emit() sends JSON to stdout and the human view to stderr — one channel per
    # call — so their concatenation is the single populated output stream.
    out = io.StringIO()
    err = io.StringIO()
    call_command("loop_preset", *args, stdout=out, stderr=err, **kwargs)
    return out.getvalue() + err.getvalue()


@django.test.override_settings(USE_TZ=True, TIME_ZONE="UTC")
class TestLoopPresetCommand(django.test.TestCase):
    def _loop(self, name: str, *, enabled: bool | None = None) -> Loop:
        return Loop.objects.create(
            name=name, delay_seconds=60, script=f"src/teatree/loops/{name}/loop.py", enabled=enabled
        )

    def test_a_newborn_preset_runs_nothing_and_is_total(self) -> None:
        # B1: every preset holds an opinion on EVERY live loop, and a newborn one says
        # off to all of them — so admitting a loop is always a deliberate edit.
        self._loop("lp-review")
        self._loop("lp-dispatch")
        _run("create", "deep-work", "--description", "deep work")
        preset = Mode.objects.get(name="deep-work")
        assert set(preset.entries) == set(Loop.objects.values_list("name", flat=True))
        assert not any(preset.entries.values())
        assert preset.description == "deep work"
        assert "deep-work" in _run("list")

    def test_edit_admits_a_loop_the_newborn_preset_refused(self) -> None:
        self._loop("lp-review")
        _run("create", "deep-work")
        _run("edit", "deep-work", "--set", "lp-review=on")
        assert Mode.objects.get(name="deep-work").entries["lp-review"] is True

    def test_edit_rejects_a_bad_entry(self) -> None:
        self._loop("lp-review")
        _run("create", "bad")
        with pytest.raises(SystemExit):
            _run("edit", "bad", "--set", "lp-review=maybe")
        assert Mode.objects.get(name="bad").entries["lp-review"] is False

    def test_use_activates_an_override(self) -> None:
        Mode.objects.create(name="present", entries={"review": True})
        _run("use", "present", "--reason", "pinned by the test")
        override = ModeOverride.objects.current()
        assert override is not None
        assert override.preset_name == "present"
        assert override.expected_lift_at is None

    def test_lift_by_is_advisory_and_nothing_expires_the_override(self) -> None:
        # A5/A7: no override auto-clears. `--lift-by` is what the watcher reminds
        # against, and the row stands until someone lifts it deliberately.
        Mode.objects.create(name="present", entries={})
        _run("use", "present", "--reason", "release freeze", "--lift-by", "2h")
        override = ModeOverride.objects.current()
        assert override is not None
        assert override.expected_lift_at is not None

    def test_use_records_reason_and_show_surfaces_it(self) -> None:
        # LP-6: --reason is stored on the override and rendered on the active WHY line.
        Mode.objects.create(name="present", entries={})
        _run("use", "present", "--reason", "release freeze")
        assert ModeOverride.objects.current().reason == "release freeze"
        payload = json.loads(_run("show", json_output=True))
        assert "release freeze" in payload["active"]["reason"]

    def test_use_without_a_reason_is_refused(self) -> None:
        # A8: without a recorded reason nothing can judge whether the posture still
        # applies, so the only possible policy would be a timer — which A6 got wrong.
        Mode.objects.create(name="present", entries={})
        with pytest.raises(SystemExit):
            _run("use", "present")
        assert ModeOverride.objects.current() is None

    def test_use_refuses_unknown_preset(self) -> None:
        with pytest.raises(SystemExit):
            _run("use", "ghost")

    def test_auto_clears_the_override(self) -> None:
        Mode.objects.create(name="present", entries={})
        _run("use", "present", "--reason", "pinned by the test")
        _run("auto")
        assert ModeOverride.objects.current() is None

    def test_show_active_reports_why_and_verdicts(self) -> None:
        # No manual override on either row, so the PRESET is the deciding layer and its
        # entry is the whole answer.
        self._loop("lp-review", enabled=None)
        self._loop("lp-dispatch", enabled=None)
        Mode.objects.create(name="present", entries={"lp-review": False, "lp-dispatch": True})
        _run("use", "present", "--reason", "pinned by the test")
        payload = json.loads(_run("show", json_output=True))
        assert payload["active"]["name"] == "present"
        assert payload["active"]["layer"] == "override"
        verdicts = {row["name"]: row for row in payload["loops"]}
        assert verdicts["lp-review"]["admitted"] is False
        assert verdicts["lp-review"]["layer"] == "override"
        assert verdicts["lp-dispatch"]["admitted"] is True
        assert verdicts["lp-dispatch"]["layer"] == "override"

    def test_show_active_none_when_no_preset(self) -> None:
        self._loop("lp-base", enabled=True)
        payload = json.loads(_run("show", json_output=True))
        assert payload["active"] is None
        assert {row["name"]: row for row in payload["loops"]}["lp-base"]["layer"] == "manual"

    def test_show_named_warns_on_unknown_loop(self) -> None:
        Mode.objects.create(name="p", entries={"nonexistent_loop": False})
        out = _run("show", "p")
        assert "nonexistent_loop" in out


@django.test.override_settings(USE_TZ=True, TIME_ZONE="UTC")
class TestTheColleagueActionAllowList(django.test.TestCase):
    def setUp(self) -> None:
        Mode.objects.update_or_create(
            name="afk", defaults={"entries": {}, "allowed_actions": ["review_request_post", "own_mr_replies"]}
        )
        Mode.objects.update_or_create(name="present", defaults={"entries": {}, "allowed_actions": ["*"]})

    def test_edit_allows_and_holds_an_action_in_one_line(self) -> None:
        _run("edit", "afk", "--action", "review_nag_post=allow", "--action", "review_request_post=hold")

        assert Mode.objects.get(name="afk").allowed_actions == ["own_mr_replies", "review_nag_post"]

    def test_edit_refuses_an_unknown_action(self) -> None:
        with pytest.raises(SystemExit):
            _run("edit", "afk", "--action", "post_everything=allow")
        assert Mode.objects.get(name="afk").allowed_actions == ["review_request_post", "own_mr_replies"]

    def test_edit_refuses_a_malformed_action_edit(self) -> None:
        with pytest.raises(SystemExit):
            _run("edit", "afk", "--action", "review_nag_post=maybe")

    def test_an_unattended_run_cannot_edit_the_colleague_actions(self) -> None:
        with (
            patch("teatree.core.mode_resolution.is_unattended_unauthorized_write", return_value=True),
            pytest.raises(SystemExit),
        ):
            _run("edit", "afk", "--action", "*=allow")

        assert Mode.objects.get(name="afk").allowed_actions == ["review_request_post", "own_mr_replies"]

    def test_holding_one_action_of_the_wildcard_lists_every_other_action(self) -> None:
        text = _run("edit", "present", "--action", "review_nag_post=hold")

        allowed = Mode.objects.get(name="present").allowed_actions
        assert "*" not in allowed
        assert "review_nag_post" not in allowed
        assert set(allowed) == {action.name for action in COLLEAGUE_ACTIONS} - {"review_nag_post"}
        assert "posts in the owner's name are held" in text

    def test_holding_the_wildcard_then_one_name_holds_everything(self) -> None:
        _run("edit", "present", "--action", "*=hold", "--action", "review_nag_post=hold")

        assert Mode.objects.get(name="present").allowed_actions == []

    def test_holding_the_wildcard_then_allowing_one_leaves_only_that_one(self) -> None:
        _run("edit", "present", "--action", "*=hold", "--action", "review_nag_post=allow")

        assert Mode.objects.get(name="present").allowed_actions == ["review_nag_post"]

    def test_show_lists_allowed_and_held_actions_beside_the_loop_verdicts(self) -> None:
        ModeOverride.objects.set_override("afk", reason="pinned by the test")

        text = _run("show")

        assert text.index("per-loop effective verdict:") < text.index("colleague actions under afk:")
        assert "allowed  review_request_post" in text
        assert "held     review_nag_post             [followup]" in text
        assert "posts in the owner's name: held" in text
        assert "tune: t3 loop preset edit afk --action <action>=allow|hold" in text

    def test_show_json_carries_each_action_state_and_the_owner_name_line(self) -> None:
        ModeOverride.objects.set_override("afk", reason="pinned by the test")

        payload = json.loads(_run("show", "--json"))

        states = {action["name"]: action["allowed"] for action in payload["actions"]}
        assert states["review_request_post"] is True
        assert states["colleague_pr_review"] is False
        assert payload["owner_name_posts"] == "held"
        assert payload["tune"] == "t3 loop preset edit afk --action <action>=allow|hold"

    def test_an_unresolved_preset_shows_posts_in_the_owners_name_as_held(self) -> None:
        ModeOverride.objects.set_override("deleted-preset", reason="names a preset nobody kept")

        payload = json.loads(_run("show", "--json"))
        text = _run("show")

        assert payload["unresolved"]
        assert payload["owner_name_posts"] == "held"
        assert all(action["allowed"] for action in payload["actions"])
        assert "could not be resolved" in text
        assert "posts in the owner's name: held" in text

    def test_show_named_present_allows_everything(self) -> None:
        payload = json.loads(_run("show", "present", "--json"))

        assert all(action["allowed"] for action in payload["actions"])
        assert payload["owner_name_posts"] == "allowed"
