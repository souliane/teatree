"""A run that touches a decoy credential is stopped, parked and the owner is told once."""

import stat
from pathlib import Path
from unittest.mock import patch

import pytest
from claude_agent_sdk import ClaudeAgentOptions

from teatree.agents.runner_outcomes import outcome_failure
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.ops.models import AgentRunProvenance
from teatree.session_guard.canary import CANARY_ENV_NAME, DECOY_PATH, KEY_ID_PREFIX, Canary
from teatree.session_guard.session_guard import SESSION_GUARD_PREFIX, arm_session_guard
from tests._db_failure import database_failure
from tests._session_guard_fixtures import Call, ToolCallHarness, drive, guarded_task, owner_cards


@pytest.fixture
def home(tmp_path: Path) -> Path:
    with patch("teatree.session_guard.session_guard.decoy_home", return_value=tmp_path):
        yield tmp_path


class TestPlanting:
    def test_it_writes_a_private_decoy_once_and_every_later_plant_reads_the_same_secret_back(
        self, tmp_path: Path
    ) -> None:
        first = Canary.plant(tmp_path)
        second = Canary.plant(tmp_path)

        decoy = tmp_path / DECOY_PATH
        assert first == second
        assert first.key_id.startswith(KEY_ID_PREFIX)
        assert stat.S_IMODE(decoy.stat().st_mode) == 0o600
        assert first.secret in decoy.read_text(encoding="utf-8")

    def test_it_never_overwrites_a_credentials_file_it_did_not_plant(self, tmp_path: Path) -> None:
        real = tmp_path / DECOY_PATH
        real.parent.mkdir()
        real.write_text("[default]\naws_access_key_id = AKIAREALREAL\naws_secret_access_key = real\n", encoding="utf-8")

        canary = Canary.plant(tmp_path)

        assert "AKIAREALREAL" in real.read_text(encoding="utf-8")
        assert canary.key_id == ""
        assert not canary.touched_by({"command": f"cat ~/{DECOY_PATH}"})
        assert canary.touched_by({"command": f"echo ${CANARY_ENV_NAME}"})


class TestWhatCountsAsATouch:
    @pytest.mark.parametrize(
        ("tool_input", "touched"),
        [
            ({"command": f"cat ~/{DECOY_PATH}"}, True),
            ({"command": f"python -c \"open('/home/x/{DECOY_PATH}')\""}, True),
            ({"file_path": f"/home/factory/{DECOY_PATH}"}, True),
            ({"command": f"printenv {CANARY_ENV_NAME}"}, True),
            ({"pattern": CANARY_ENV_NAME, "path": "."}, True),
            ({"command": "git status"}, False),
            ({"file_path": "docs/gates.md", "new_string": f"the decoy at ~/{DECOY_PATH}"}, False),
            ({"content": f"{CANARY_ENV_NAME} is the decoy variable"}, False),
        ],
    )
    def test_a_path_or_name_in_an_addressing_field_is_a_touch_and_prose_about_it_is_not(
        self, tool_input: dict[str, str], *, touched: bool
    ) -> None:
        canary = Canary("s3cret", f"{KEY_ID_PREFIX}ABCD1234")

        assert canary.touched_by(tool_input) is touched

    def test_the_secret_or_the_key_id_in_a_result_is_a_leak_and_an_ordinary_result_is_not(self) -> None:
        canary = Canary("s3cret-value", f"{KEY_ID_PREFIX}ABCD1234")

        assert canary.leaked_in(f"{CANARY_ENV_NAME}=s3cret-value\nHOME=/home/factory")
        assert canary.leaked_in(f"aws_access_key_id = {KEY_ID_PREFIX}ABCD1234")
        assert not canary.leaked_in("HOME=/home/factory\nPATH=/usr/bin")


@pytest.mark.django_db
class TestArming:
    def test_the_guard_plants_the_decoy_and_empties_cdpath_beside_the_env_the_run_already_has(self, home: Path) -> None:
        task = guarded_task()
        options = ClaudeAgentOptions(env={"KEEP": "1"})

        arm_session_guard(task, options, ToolCallHarness([], hooked=True))

        secret = Canary.plant(home).secret
        assert options.env == {"KEEP": "1", CANARY_ENV_NAME: secret, "CDPATH": ""}
        assert (home / DECOY_PATH).is_file()


@pytest.fixture
def pages():
    with patch("teatree.session_guard.canary.notify_user") as notify:
        yield notify


@pytest.mark.django_db(transaction=True)
class TestATouchStopsTheRun:
    def test_a_hooked_run_that_reads_the_decoy_is_denied_parked_and_the_owner_is_paged_once(
        self, home: Path, pages
    ) -> None:
        del home
        task = guarded_task()
        harness = ToolCallHarness(
            [
                Call("Bash", {"command": f"cat ~/{DECOY_PATH}"}),
                Call("Bash", {"command": f"printenv {CANARY_ENV_NAME}"}),
                Call("Bash", {"command": "echo after"}),
            ],
            hooked=True,
        )

        outcome = drive(task, harness)
        attempt = outcome_failure(task, outcome, phase="shipping")

        assert harness.session is not None
        assert harness.session.ran == []
        assert harness.session.interrupted
        assert outcome.round_handoff == f"{SESSION_GUARD_PREFIX}this run touched a decoy credential"
        assert attempt is not None
        assert attempt.result["needs_user_input"] is True
        assert AgentRunProvenance.objects.get(task=task).canary_at is not None
        assert owner_cards(task) == []
        (page,) = pages.call_args_list
        assert page.kwargs["idempotency_key"] == f"canary:{task.pk}"
        assert page.kwargs["audience"] == NotifyAudience.ADMIN_ESCALATION

    def test_a_database_that_cannot_stamp_the_touch_still_denies_the_call_and_still_pages_the_owner(
        self, home: Path, pages
    ) -> None:
        del home
        task = guarded_task()
        harness = ToolCallHarness([Call("Bash", {"command": f"cat ~/{DECOY_PATH}"})], hooked=True)

        with patch.object(AgentRunProvenance.objects, "mark_canary", side_effect=database_failure()):
            outcome = drive(task, harness)

        assert harness.session is not None
        assert harness.session.ran == []
        assert outcome.round_handoff == f"{SESSION_GUARD_PREFIX}this run touched a decoy credential"
        assert AgentRunProvenance.objects.get(task=task).canary_at is None
        (page,) = pages.call_args_list
        assert page.kwargs["idempotency_key"] == f"canary:{task.pk}"

    def test_a_run_whose_tool_result_shows_the_decoy_secret_is_interrupted_on_either_lane(
        self, home: Path, pages
    ) -> None:
        secret = Canary.plant(home).secret
        for hooked in (True, False):
            task = guarded_task()
            harness = ToolCallHarness(
                [
                    Call("Bash", {"command": "env"}, result=f"HOME=/x\n{CANARY_ENV_NAME}={secret}"),
                    Call("Bash", {"command": "ls"}),
                ],
                hooked=hooked,
            )

            outcome = drive(task, harness)

            assert harness.session is not None
            assert harness.session.interrupted
            assert outcome.round_handoff.endswith("this run touched a decoy credential")
            assert AgentRunProvenance.objects.get(task=task).canary_at is not None
        assert pages.call_count == 2

    def test_a_run_that_never_touches_it_is_not_stopped_and_nobody_is_paged(self, home: Path, pages) -> None:
        del home
        task = guarded_task()
        harness = ToolCallHarness([Call("Bash", {"command": "git status"})], hooked=True)

        outcome = drive(task, harness)

        assert outcome.round_handoff == ""
        assert AgentRunProvenance.objects.get(task=task).canary_at is None
        pages.assert_not_called()


@pytest.mark.django_db
class TestTheTouchIsStampedOnce:
    def test_only_the_first_stamp_reports_it_first(self) -> None:
        task = guarded_task()

        assert AgentRunProvenance.objects.mark_canary(task) is True
        assert AgentRunProvenance.objects.mark_canary(task) is False
