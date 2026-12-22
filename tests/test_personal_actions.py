"""``FACTORY_PERSONAL_ACTIONS`` lists the risky actions an instance may take; personal implies the listed default."""

import ast
import logging
import os
from collections import Counter
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TestCase

import teatree
from teatree.cli.review.send_routing import route_forge_send
from teatree.core.colleague_actions import COLLEAGUE_ACTIONS, REVIEW_TEXT_ACTIONS
from teatree.core.mode_resolution import (
    PresetBeyondCeilingError,
    colleague_action_allowed,
    owner_voice_forbidden,
    refuse_a_preset_beyond_the_ceiling,
    set_mode_override,
)
from teatree.core.models import Mode, ModeOverride
from teatree.core.on_behalf_gate_recorded import action_held
from teatree.core.review.outbound_wording import outbound_text_refusal, wording_refusal
from teatree.core.send_proxy import WordingRefusedError, route_forge_write
from teatree.deployment_mode import ALL_LISTED, MODE_SETTING, PERSONAL_ACTIONS, SWITCHES
from teatree.loops.preset_seed import seed_default_presets_and_schedules
from teatree.loops.seed import seed_default_loops_and_prompts
from teatree.loops.worker import LoopWorker
from teatree.on_behalf_gate import OnBehalfContext
from teatree.personal_actions import PERSONAL_ACTIONS_SETTING, RiskyAction, can_act, merges_as_the_owner
from teatree.utils.throttled_log import reset_throttle
from tests._declared_repos import declaring, entry
from tests._merges_without_e2e import merging_without_e2e

SOURCE = Path(teatree.__file__).parent
CEILING_ONLY = {
    "OWN_MR_REPLIES",
    "POST_EVIDENCE",
    "TICKET_NOTE",
    "COLLEAGUE_PR_REVIEW",
    "REVIEW_REQUEST_POST",
    "REVIEW_REQUEST_RESUME_POST",
    "REVIEW_NAG_POST",
    "MERGE_REACTION",
    "REVIEW_DONE_REACTION",
}
PERSONAL = {MODE_SETTING: "personal"}
EVERYTHING = {**PERSONAL, PERSONAL_ACTIONS_SETTING: "all"}
DEFAULT_LIST = frozenset(PERSONAL_ACTIONS.split(","))
REGISTERED = frozenset(action.name for action in COLLEAGUE_ACTIONS)
LISTED_PRESET = "listed"


@pytest.fixture(autouse=True)
def _no_switch_set(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (MODE_SETTING, *SWITCHES):
        monkeypatch.delenv(name, raising=False)
    reset_throttle()


#: A company instance with no list runs the e2e judgement at merge; ``all`` or a list naming it skips it.
COMPANY_DEFAULT = set(RiskyAction) - {RiskyAction.MERGE_WITHOUT_E2E}


@pytest.mark.parametrize(
    "configured", [PERSONAL, {PERSONAL_ACTIONS_SETTING: "none"}, {PERSONAL_ACTIONS_SETTING: "own_mr_merge"}]
)
def test_the_merge_fixture_only_adds_the_e2e_opt_out(configured: dict[str, str]) -> None:
    with patch.dict(os.environ, configured):
        configured_permissions = {action for action in RiskyAction if can_act(action)}
        with merging_without_e2e():
            fixture_permissions = {action for action in RiskyAction if can_act(action)}

    assert fixture_permissions == configured_permissions | {RiskyAction.MERGE_WITHOUT_E2E}


def _set(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)


@pytest.mark.parametrize(
    ("env", "allowed"),
    [
        ({}, COMPANY_DEFAULT),
        ({PERSONAL_ACTIONS_SETTING: ""}, COMPANY_DEFAULT),
        ({PERSONAL_ACTIONS_SETTING: " \t"}, COMPANY_DEFAULT),
        (PERSONAL, {RiskyAction(name) for name in DEFAULT_LIST}),
        ({**PERSONAL, PERSONAL_ACTIONS_SETTING: ""}, {RiskyAction(name) for name in DEFAULT_LIST}),
        ({PERSONAL_ACTIONS_SETTING: "none"}, set()),
        ({**PERSONAL, PERSONAL_ACTIONS_SETTING: "none"}, set()),
        ({PERSONAL_ACTIONS_SETTING: "all"}, set(RiskyAction)),
        ({**PERSONAL, PERSONAL_ACTIONS_SETTING: " all "}, set(RiskyAction)),
        (
            {PERSONAL_ACTIONS_SETTING: " solo_merge , own_mr_merge "},
            {RiskyAction.SOLO_MERGE, RiskyAction.OWN_MR_MERGE},
        ),
        ({**PERSONAL, PERSONAL_ACTIONS_SETTING: "review_publish_live"}, {RiskyAction.REVIEW_PUBLISH_LIVE}),
    ],
)
def test_every_action_follows_the_mode_unless_the_switch_lists_actions(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], allowed: set[RiskyAction]
) -> None:
    _set(monkeypatch, env)

    assert {action for action in RiskyAction if can_act(action)} == allowed


def test_a_personal_instance_asks_for_review_posts_reviews_and_approves_but_never_merges_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set(monkeypatch, PERSONAL)

    assert {action.value for action in RiskyAction} >= DEFAULT_LIST
    assert {action.value for action in RiskyAction if can_act(action)} == DEFAULT_LIST
    assert {
        RiskyAction.REVIEW_REQUEST_POST,
        RiskyAction.REVIEW_REQUEST_RESUME_POST,
        RiskyAction.COLLEAGUE_PR_REVIEW,
        RiskyAction.REVIEW_PUBLISH_LIVE,
        RiskyAction.COLLEAGUE_APPROVE,
    } <= DEFAULT_LIST
    assert RiskyAction.SOLO_MERGE not in {action for action in RiskyAction if can_act(action)}


def test_every_action_that_shares_a_colleague_action_name_is_a_registered_colleague_action() -> None:
    registered = {action.name for action in COLLEAGUE_ACTIONS}

    assert {action.value for action in RiskyAction if action.name in CEILING_ONLY} <= registered


def _asked_actions(root: Path) -> tuple[Counter[str], list[str]]:
    """The ``RiskyAction`` members each ``can_act`` call under *root* names, and the calls that name one otherwise."""
    asked: Counter[str] = Counter()
    stray: list[str] = []
    for path in root.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (
                isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == "can_act"
            ):
                continue
            action = node.args[0] if node.args else None
            if isinstance(action, ast.Attribute) and getattr(action.value, "id", "") == "RiskyAction":
                asked[action.attr] += 1
            else:
                stray.append(f"{path.relative_to(root).as_posix()}:{node.lineno}")
    return asked, stray


def test_every_action_is_asked_by_name_through_the_enum_or_reaches_a_preset_through_the_ceiling(
    tmp_path: Path,
) -> None:
    asked, stray = _asked_actions(SOURCE)

    assert stray == []
    assert set(asked) == {action.name for action in RiskyAction} - CEILING_ONLY

    planted = tmp_path / "planted.py"
    planted.write_text("can_act('own_mr_merge')\ncan_act(RiskyAction.SOLO_MERGE)\n", encoding="utf-8")
    assert _asked_actions(tmp_path) == (Counter({"SOLO_MERGE": 1}), ["planted.py:1"])


@pytest.mark.parametrize("listed", ["own_mr_merge,solo-merge", "all,solo_merge", "none,solo_merge"])
def test_a_misspelled_action_or_a_list_word_among_names_stops_the_asker_instead_of_refusing_silently(
    monkeypatch: pytest.MonkeyPatch, listed: str
) -> None:
    _set(monkeypatch, {PERSONAL_ACTIONS_SETTING: listed})

    with pytest.raises(ValueError, match=rf"{listed}.*expected a comma list of none, all, own_mr_replies"):
        can_act(RiskyAction.OWN_MR_MERGE)


def test_a_refusal_is_said_once_per_action_and_window(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _set(monkeypatch, PERSONAL)
    with (
        caplog.at_level(logging.INFO, logger="teatree.personal_actions"),
        patch("teatree.utils.throttled_log.time.monotonic", side_effect=[1000.0, 1100.0, 1100.0, 1400.0]),
    ):
        can_act(RiskyAction.SOLO_MERGE)
        can_act(RiskyAction.SOLO_MERGE)
        can_act(RiskyAction.MERGE_WITHOUT_E2E)
        can_act(RiskyAction.SOLO_MERGE)
        can_act(RiskyAction.OWN_MR_MERGE)

    said = [record.getMessage() for record in caplog.records if record.name == "teatree.personal_actions"]
    assert said == [
        f"{action} is refused on this instance ({PERSONAL_ACTIONS_SETTING})"
        for action in (RiskyAction.SOLO_MERGE, RiskyAction.MERGE_WITHOUT_E2E, RiskyAction.SOLO_MERGE)
    ]


def test_only_a_personal_instance_without_solo_merge_merges_as_its_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    assert not merges_as_the_owner()

    _set(monkeypatch, PERSONAL)
    assert merges_as_the_owner()

    _set(monkeypatch, {PERSONAL_ACTIONS_SETTING: "own_mr_merge,solo_merge"})
    assert not merges_as_the_owner()


@pytest.mark.django_db
class TestTheListIsTheCeilingOfEveryPreset:
    @pytest.fixture(autouse=True)
    def _presets(self) -> None:
        seed_default_loops_and_prompts()
        seed_default_presets_and_schedules()

    def test_a_preset_that_allows_everything_cannot_widen_a_personal_instance(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ModeOverride.objects.set_override("present", reason="the shipped preset that allows every action")
        everything = [action.name for action in COLLEAGUE_ACTIONS]

        assert all(colleague_action_allowed(name) for name in everything)
        assert not owner_voice_forbidden()

        _set(monkeypatch, PERSONAL)
        assert {name for name in everything if colleague_action_allowed(name)} == DEFAULT_LIST & REGISTERED
        assert owner_voice_forbidden()

    @pytest.mark.parametrize("name", ["review_nag_post", "merge_reaction", "review_done_reaction"])
    def test_an_explicit_action_can_run_only_under_a_preset_that_lists_it(
        self, monkeypatch: pytest.MonkeyPatch, name: str
    ) -> None:
        _set(monkeypatch, {**PERSONAL, PERSONAL_ACTIONS_SETTING: name})
        Mode.objects.create(name=LISTED_PRESET, allowed_actions=[name])
        set_mode_override(LISTED_PRESET, reason="one explicit action", authorized_by="admin")
        assert {candidate for candidate in REGISTERED if colleague_action_allowed(candidate)} == {name}
        assert owner_voice_forbidden()
        set_mode_override("off", reason="hold all actions", authorized_by="admin")
        assert not colleague_action_allowed(name)

    def test_the_ceiling_holds_when_the_preset_cannot_be_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _set(monkeypatch, PERSONAL)
        with patch("teatree.core.mode_resolution._resolve_active_mode", side_effect=RuntimeError("unreadable")):
            assert not colleague_action_allowed("merge_reaction")
            assert colleague_action_allowed("own_mr_merge")

    def test_a_preset_that_allows_everything_is_refused_in_personal_mode_and_a_listing_preset_is_not(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        present = Mode.objects.get(name="present")
        listed = sorted(DEFAULT_LIST & REGISTERED)
        Mode.objects.create(name=LISTED_PRESET, entries=dict(present.entries), allowed_actions=listed)
        _set(monkeypatch, PERSONAL)

        with pytest.raises(ValidationError, match="allows every action"):
            set_mode_override("present", reason="the shipped preset", authorized_by="admin")
        set_mode_override(LISTED_PRESET, reason="the daily preset", authorized_by="admin")

        refuse_a_preset_beyond_the_ceiling()

    def test_a_worker_of_a_personal_instance_does_not_start_under_a_preset_that_allows_everything(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ModeOverride.objects.set_override("present", reason="the shipped preset that allows every action")
        refuse_a_preset_beyond_the_ceiling()
        _set(monkeypatch, PERSONAL)

        with pytest.raises(PresetBeyondCeilingError, match="allows every action"):
            LoopWorker().run()

    def test_the_worker_command_says_the_refusal_in_one_line_and_exits(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def refuse(_worker: object) -> None:
            msg = "preset present allows every action"
            raise PresetBeyondCeilingError(msg)

        monkeypatch.setattr("teatree.core.management.commands.worker.require_kubernetes", lambda: None)
        monkeypatch.setattr("teatree.loops.worker.LoopWorker.run", refuse)
        said = StringIO()

        with pytest.raises(SystemExit) as stopped:
            call_command("worker", stderr=said)

        assert stopped.value.code == 1
        assert said.getvalue().strip() == "worker not started: preset present allows every action"

    def test_a_first_init_seeds_a_present_preset_the_worker_starts_under(self, monkeypatch: pytest.MonkeyPatch) -> None:
        Mode.objects.all().delete()
        _set(monkeypatch, PERSONAL)

        seed_default_presets_and_schedules()

        present = Mode.objects.get(name="present")
        assert set(present.allowed_actions) == DEFAULT_LIST & REGISTERED
        set_mode_override("present", reason="the shipped preset", authorized_by="admin")
        refuse_a_preset_beyond_the_ceiling()

    def test_a_first_init_of_a_company_instance_seeds_a_present_preset_that_allows_everything(self) -> None:
        Mode.objects.all().delete()

        seed_default_presets_and_schedules()

        assert Mode.objects.get(name="present").allowed_actions == ["*"]

    def test_a_personal_instance_that_allows_everything_takes_a_preset_that_allows_everything(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _set(monkeypatch, EVERYTHING)

        set_mode_override("present", reason="the shipped preset", authorized_by="admin")
        refuse_a_preset_beyond_the_ceiling()

        assert all(colleague_action_allowed(action.name) for action in COLLEAGUE_ACTIONS)
        assert not owner_voice_forbidden()
        assert not merges_as_the_owner()


SCREEN_TEXT = "the permission list is read twice in this loop"


@pytest.mark.parametrize(
    ("text", "refused"),
    [
        (SCREEN_TEXT, True),
        ("rename this variable to say what it holds", False),
        ("this was written by the review bot", True),
        ("Generated with Claude", True),
    ],
)
def test_the_wording_screen_keeps_sensitive_and_machinery_wording_off_a_repo_surface_of_a_personal_instance(
    monkeypatch: pytest.MonkeyPatch, text: str, *, refused: bool
) -> None:
    _set(monkeypatch, PERSONAL)

    assert bool(wording_refusal(text)) is refused


@pytest.mark.parametrize("listed", [ALL_LISTED, "", "own_mr_merge,review_publish_live"])
def test_the_wording_screen_runs_whatever_the_action_list_says(monkeypatch: pytest.MonkeyPatch, listed: str) -> None:
    _set(monkeypatch, {**PERSONAL, PERSONAL_ACTIONS_SETTING: listed})

    assert outbound_text_refusal("post_review_findings", "this was found by the review bot")
    assert outbound_text_refusal("post_review_nit", "Generated with Claude")
    assert not outbound_text_refusal("post_review_findings", "rename this variable to say what it holds")


def test_a_company_instance_screens_the_same_wording_as_a_personal_one() -> None:
    assert wording_refusal(SCREEN_TEXT)
    assert wording_refusal("this was found by the review bot")
    assert not wording_refusal("rename this variable to say what it holds")


class TestOnePlaceForThePublishChecks(TestCase):
    """Every review text leaves through ``route_forge_write``, so its screen runs there for each publish path."""

    def setUp(self) -> None:
        listed = {PERSONAL_ACTIONS_SETTING: "own_mr_merge,review_publish_live", MODE_SETTING: ""}
        self.enterContext(patch.dict(os.environ, listed))
        self.enterContext(patch("teatree.core.send_proxy._safe_allowlist_check", return_value=True))

    @staticmethod
    def _send(action: str, text: str) -> str:
        return route_forge_write(
            forge="gitlab", repo="group-a/project", text=text, action=action, target="group-a/project!3"
        )

    def test_every_review_text_action_is_screened_the_same_way(self) -> None:
        for action in sorted(REVIEW_TEXT_ACTIONS):
            with self.subTest(action=action):
                assert self._send(action, "rename this variable to say what it holds")
                with pytest.raises(WordingRefusedError, match="stays with the owner"):
                    self._send(action, SCREEN_TEXT)

    def test_a_text_that_is_not_a_review_is_not_screened_on_an_own_repository_and_a_review_is(self) -> None:
        with declaring([entry("project", "group-a/project")]):
            assert self._send("ticket_create_sub", SCREEN_TEXT)
        with patch.dict(os.environ, {PERSONAL_ACTIONS_SETTING: ""}), pytest.raises(WordingRefusedError):
            self._send("post_review_nit", SCREEN_TEXT)

    def test_the_cli_review_note_and_the_nit_comment_paths_are_stopped_by_it_too(self) -> None:
        _note, refusal = route_forge_send(repo="group-a/project", mr=3, action="post_comment", note=SCREEN_TEXT)

        assert refusal.startswith("comment check")
        with pytest.raises(WordingRefusedError):
            route_forge_write(
                forge="gitlab",
                repo="group-a/project",
                text=SCREEN_TEXT,
                action="post_review_nit",
                target="group-a/project#3",
            )

    def test_a_colleague_review_posts_only_when_the_instance_lists_it_whichever_path_asks_the_on_behalf_gate(
        self,
    ) -> None:
        own = OnBehalfContext(own_mr=True)
        with (
            patch("teatree.core.overlay_loader.get_all_overlays", return_value={}),
            patch("teatree.core.on_behalf_gate_recorded.colleague_action_allowed", return_value=True),
        ):
            assert not action_held("post_review_findings")
            assert not action_held("post_review_nit")
            with patch.dict(os.environ, {PERSONAL_ACTIONS_SETTING: "own_mr_merge"}):
                assert action_held("post_review_findings")
                assert action_held("post_review_nit")
                assert action_held("post_comment")
                assert not action_held("reply_to_discussion", own)
                assert not action_held("post_evidence")
