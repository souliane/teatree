import json
import pickle  # noqa: S403 — exercises serialization refusal with a fake value
import subprocess
from collections.abc import Iterator
from contextlib import AbstractContextManager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
import pytest
from claude_agent_sdk import ResultMessage
from django.core.exceptions import ImproperlyConfigured
from django.forms.models import model_to_dict
from django.test import TestCase
from django.utils import timezone

from teatree.agents.runner_failure_taxonomy import error_result_reason
from teatree.core.modelkit.task_failure_taxonomy import HALT_STAMP, FailureKind
from teatree.core.models import (
    BotPing,
    ConfigSetting,
    DeferredQuestion,
    EscalationRequest,
    Session,
    Task,
    TaskAttempt,
    Ticket,
)
from teatree.forge_identity import Action, Identity, Kind, Refusal, TokenHandle, denied, resolve
from teatree.forge_identity.forge_auth import ForgeLogin
from teatree.forge_identity.lanes import push_lane
from teatree.forge_writer import tokens as tokens_module
from teatree.forge_writer.fingerprint import fingerprint
from teatree.forge_writer.relay import ForgeWriterRelay
from teatree.forge_writer.tokens import BotTokenStore
from teatree.forge_writer.user_fallback import UserFallbackStore
from teatree.forge_writer.views import health
from teatree.forge_writes.limits import WriteLimits
from teatree.loop.transient_requeue import requeue_transient_failed
from teatree.loop.transient_requeue_halt import _escalate_once
from teatree.ops.models import CapabilityFact, ForgeWrite, Operator
from teatree.seam_default import overlay_settings
from teatree.seam_default.credentials import BotCredential
from teatree.secret_store.secret_value import SecretValueError, one_line_value
from teatree.utils.env import RUN_TASK_ENV
from tests._control_store import ControlStore
from tests._factory_store_fakes import FakeVenue, fake_venue
from tests._followup_forge_kit import declare_write_log_channel

CANARY = "CANARY-not-a-real-token-0000"
BOT = "CANARY-not-a-real-token-1111"
PROJECT = "example/product"
RULED = "example-group/example-product"
SLOW = "slow"


def answer(url: str, **kwargs: object) -> httpx.Response:
    token = kwargs["headers"]["PRIVATE-TOKEN"]
    data = {"id": 71, "username": "operator", "access_level": 30}
    status = 404 if token == BOT else 200
    if url.endswith("/user"):
        status = 200
    if "personal_access_tokens/self" in url:
        status = 200
        data = {"scopes": ["write_repository"], "user_id": 71, "expires_at": "2099-01-01", "revoked": False}
    return httpx.Response(status, json=data, request=httpx.Request("GET", url))


@pytest.fixture
def grant_venue(cold_config_store: ControlStore, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeVenue]:
    with fake_venue() as venue:
        ConfigSetting.objects.set_value("overlays", {"t3-teatree": {}})
        Operator.objects.all().delete()
        Operator.objects.create(gitlab_handle="operator", role="admin", holds_merge_pool=True)
        venue.hold(overlay_settings.GITLAB_FACTORY_BOT_TOKEN_PASS_KEY, BOT)
        venue.hold("gitlab/user/operator/token", CANARY)
        monkeypatch.setenv("FACTORY_ROLE", "worker")
        monkeypatch.setenv(RUN_TASK_ENV, "example-task")
        monkeypatch.setattr("teatree.forge_client.pool.api.get", answer)
        declare_write_log_channel(monkeypatch)
        yield venue


def _bot_reads(url: str, **kwargs: object) -> httpx.Response:
    response = answer(url, **kwargs)
    return httpx.Response(200, json=response.json() | {"access_level": 20}, request=response.request)


def _gitlab_silent() -> AbstractContextManager[object]:
    return patch("teatree.forge_client.pool.api.get", side_effect=httpx.ReadTimeout(SLOW))


def _later(seconds: int) -> AbstractContextManager[object]:
    return patch("django.utils.timezone.now", return_value=timezone.now() + timedelta(seconds=seconds))


def _gitlab_answers(status: int) -> AbstractContextManager[object]:
    def refuse(url: str, **_kwargs: object) -> httpx.Response:
        return httpx.Response(status, json={}, request=httpx.Request("GET", url))

    return patch("teatree.forge_client.pool.api.get", side_effect=refuse)


def _counted_silence(calls: list[str]) -> AbstractContextManager[object]:
    def silent(url: str, **_kwargs: object) -> httpx.Response:
        calls.append(url)
        raise httpx.ReadTimeout(SLOW)

    return patch("teatree.forge_client.pool.api.get", side_effect=silent)


def _bot_unavailable(url: str, **kwargs: object) -> httpx.Response:
    response = answer(url, **kwargs)
    if kwargs["headers"]["PRIVATE-TOKEN"] == BOT:
        return httpx.Response(503, request=response.request)
    return response


FACTORY_REPO = "example-group/tooling/example-factory"


class TestCapabilityFailureHandling(TestCase):
    def test_runner_wrapped_failure_never_requeues_or_announces_to_the_owner(self) -> None:
        message = ResultMessage(
            subtype="error_during_execution",
            duration_ms=1,
            duration_api_ms=1,
            is_error=True,
            num_turns=1,
            session_id="example-session",
            result=str(Refusal(Action.GIT_PUSH, PROJECT, "no entry", remedy="store example-entry")),
        )
        reason = error_result_reason(message)
        assert reason.startswith("result_error: subtype=error_during_execution — capability_missing:")
        ticket = Ticket.objects.create(issue_url="architectural-review://example", overlay="t3-teatree")
        task = Task.objects.create(
            ticket=ticket, session=Session.objects.create(ticket=ticket), phase="architectural_review"
        )
        task.fail(reason=reason, by_holder=True)
        attempt = TaskAttempt.objects.create(task=task, error=reason, ended_at=timezone.now(), exit_code=1)
        assert task.failure_kind == attempt.failure_kind == FailureKind.CAPABILITY_MISSING
        with (
            patch("teatree.loop.transient_requeue_halt.announce_failed") as announce,
            self.captureOnCommitCallbacks(execute=True),
        ):
            assert requeue_transient_failed() == 0
            assert requeue_transient_failed() == 0
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert HALT_STAMP in task.execution_reason
        announce.assert_not_called()
        assert not DeferredQuestion.objects.exists()
        assert not EscalationRequest.objects.exists()
        assert not BotPing.objects.exists()

    def test_recorded_task_failure_without_an_attempt_never_announces_to_the_owner(self) -> None:
        for index, previous_error in enumerate(
            (None, "", "AssertionError: example earlier", "result_error: example earlier")
        ):
            with self.subTest(previous_error=previous_error):
                ticket = Ticket.objects.create(
                    issue_url=f"architectural-review://example-{index}", overlay="t3-teatree"
                )
                task = Task.objects.create(
                    ticket=ticket, session=Session.objects.create(ticket=ticket), phase="architectural_review"
                )
                if previous_error is not None:
                    TaskAttempt.objects.create(task=task, error=previous_error, exit_code=1)
                task.fail(reason="capability_missing: store example-entry", by_holder=True)
                with (
                    patch("teatree.loop.transient_requeue_halt.announce_failed") as announce,
                    self.captureOnCommitCallbacks(execute=True),
                ):
                    assert requeue_transient_failed() == 0
                task.refresh_from_db()
                assert task.status == Task.Status.FAILED
                announce.assert_not_called()
                assert not DeferredQuestion.objects.exists()
                assert not EscalationRequest.objects.exists()
                assert not BotPing.objects.exists()

    def test_direct_halt_never_announces_a_capability_failure(self) -> None:
        ticket = Ticket.objects.create(issue_url="architectural-review://example", overlay="t3-teatree")
        task = Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket),
            phase="architectural_review",
            status=Task.Status.FAILED,
        )
        TaskAttempt.objects.create(task=task, error="capability_missing: store example-entry", exit_code=1)
        with (
            patch("teatree.loop.transient_requeue_halt.announce_failed") as announce,
            self.captureOnCommitCallbacks(execute=True),
        ):
            _escalate_once(task, reason="example halt")
        announce.assert_not_called()
        assert not DeferredQuestion.objects.exists()
        assert not EscalationRequest.objects.exists()
        assert not BotPing.objects.exists()

    def test_review_capability_failure_never_announces_to_the_owner(self) -> None:
        ticket = Ticket.objects.create(issue_url="architectural-review://example", overlay="t3-teatree")
        task = Task.objects.create(
            ticket=ticket, session=Session.objects.create(ticket=ticket), phase="architectural_review"
        )
        reason = str(Refusal(Action.GIT_PUSH, PROJECT, "no entry; store example-entry"))
        task.fail(reason=reason, by_holder=True)
        attempt = TaskAttempt.objects.create(task=task, error=reason, ended_at=timezone.now(), exit_code=1)
        with (
            patch("teatree.loop.transient_requeue_halt.announce_failed") as announce,
            self.captureOnCommitCallbacks(execute=True),
        ):
            assert requeue_transient_failed() == 0
            assert requeue_transient_failed() == 0
        task.refresh_from_db()
        assert task.failure_kind == attempt.failure_kind == FailureKind.CAPABILITY_MISSING
        assert task.failure_reason == reason
        assert HALT_STAMP in task.execution_reason
        assert not DeferredQuestion.objects.exists()
        assert not EscalationRequest.objects.exists()
        assert not BotPing.objects.exists()
        announce.assert_not_called()


@pytest.mark.parametrize("protocol", range(pickle.HIGHEST_PROTOCOL + 1))
def test_canary_pickle_surface_carries_only_the_identity_snapshot(protocol: int) -> None:
    identity = Identity(
        Kind.USER_FALLBACK,
        "operator",
        PROJECT,
        Action.GIT_PUSH,
        4,
        fingerprint=fingerprint(CANARY),
        token=TokenHandle(CANARY),
    )
    for value in (identity, identity.credential()):
        with pytest.raises(TypeError, match="cannot be serialized") as caught:
            pickle.dumps(value, protocol=protocol)
        assert CANARY not in str(caught.value)
    snapshot = pickle.dumps(replace(identity, token=None), protocol=protocol)
    assert CANARY.encode() not in snapshot
    assert fingerprint(CANARY).encode() in snapshot


@pytest.mark.real_secret_store
class TestForgeIdentityGrants:
    @pytest.mark.django_db
    def test_uncovered_action_continues_with_one_day_grant(self, grant_venue: FakeVenue) -> None:
        before = timezone.now()
        identity = resolve(PROJECT, Action.GIT_PUSH)
        row = ForgeWrite.objects.get(kind="capability_grant")
        detail = json.loads(row.reason)
        assert identity.credential().env()["FACTORY_GITLAB_PUSH_TOKEN"] == CANARY
        assert identity.expires_on == before.date() + timedelta(days=1)
        assert (row.project_path, row.identity_kind, row.account, row.run_id) == (
            PROJECT,
            Kind.USER_FALLBACK,
            "operator",
            "example-task",
        )
        assert row.created_at >= before
        assert detail["granted_by"] == "grant route"
        assert detail["action"] == Action.GIT_PUSH
        assert PROJECT in detail["why"]
        assert "project HTTP 404" in detail["why"]
        assert detail["until"] == identity.expires_on.isoformat()
        assert row.fingerprint == fingerprint(CANARY)
        assert row.status in ForgeWrite.UNCOUNTED
        assert not DeferredQuestion.objects.exists()
        assert not EscalationRequest.objects.exists()
        assert not BotPing.objects.exists()

    @pytest.mark.django_db
    def test_a_ledger_that_cannot_be_written_still_serves_the_grant(
        self, grant_venue: FakeVenue, caplog: pytest.LogCaptureFixture
    ) -> None:
        from django.db import DatabaseError

        with (
            patch.object(ForgeWrite.objects, "create", side_effect=DatabaseError("ledger unavailable")),
            caplog.at_level("INFO", logger="teatree.forge_identity.grants"),
        ):
            identity = resolve(PROJECT, Action.GIT_PUSH)
        assert identity.credential().env()["FACTORY_GITLAB_PUSH_TOKEN"] == CANARY
        lines = [json.loads(r.getMessage()) for r in caplog.records if r.getMessage().startswith("{")]
        assert [line["event"] for line in lines] == ["capability_grant"]
        assert lines[0]["fingerprint"] == fingerprint(CANARY)
        assert CANARY not in caplog.text

    @pytest.mark.django_db
    def test_read_without_project_entry_uses_reporter_and_records_grant(self, grant_venue: FakeVenue) -> None:
        def reporter(url: str, **kwargs: object) -> httpx.Response:
            response = answer(url, **kwargs)
            return httpx.Response(200, json=response.json() | {"access_level": 20}, request=response.request)

        with patch("teatree.forge_client.pool.api.get", side_effect=reporter):
            identity = resolve(PROJECT, Action.READ)
        assert identity.kind is Kind.BOT_ACCOUNT
        assert identity.credential().env()["FACTORY_GITLAB_PUSH_TOKEN"] == BOT
        row = ForgeWrite.objects.get(kind="capability_grant")
        assert row.fingerprint == fingerprint(BOT)
        assert "access level 20" in json.loads(row.reason)["why"]

    @pytest.mark.django_db
    def test_read_keeps_the_bot_when_gitlab_does_not_answer_the_probe_after_the_fact_expired(
        self,
        grant_venue: FakeVenue,
    ) -> None:
        with patch("teatree.forge_client.pool.api.get", side_effect=_bot_reads):
            first = resolve(PROJECT, Action.READ)
        expires_at = CapabilityFact.objects.get().expires_at
        with _gitlab_silent(), _later(61):
            identity = resolve(PROJECT, Action.READ)
        assert identity.kind is Kind.BOT_ACCOUNT
        assert identity.fingerprint == first.fingerprint
        assert "last measured" in identity.reason
        assert "ReadTimeout" in identity.reason
        assert CapabilityFact.objects.get().expires_at == expires_at
        assert not ForgeWrite.objects.filter(kind="capability_missing").exists()

    @pytest.mark.django_db
    def test_read_measures_again_once_after_a_timeout_and_records_the_fresh_fact(self, grant_venue: FakeVenue) -> None:
        calls: list[str] = []

        def slow_first_call(url: str, **kwargs: object) -> httpx.Response:
            calls.append(url)
            if len(calls) == 1:
                raise httpx.ReadTimeout(SLOW)
            return _bot_reads(url, **kwargs)

        with patch("teatree.forge_client.pool.api.get", side_effect=slow_first_call):
            identity = resolve(PROJECT, Action.READ)
        assert identity.kind is Kind.BOT_ACCOUNT
        assert identity.reason == "access level 20"
        assert len(calls) == 4
        assert CapabilityFact.objects.get().capable
        assert not ForgeWrite.objects.filter(kind="capability_missing").exists()

    @pytest.mark.django_db
    def test_read_never_serves_a_denied_fact_when_gitlab_does_not_answer(self, grant_venue: FakeVenue) -> None:
        with patch("teatree.forge_client.pool.api.get", side_effect=_bot_reads):
            denied(resolve(PROJECT, Action.READ), httpx.codes.FORBIDDEN)
        with _gitlab_silent(), _later(301), pytest.raises(Refusal, match=r"^capability_missing:"):
            resolve(PROJECT, Action.READ)

    @pytest.mark.django_db
    @pytest.mark.parametrize("status", [httpx.codes.UNAUTHORIZED, httpx.codes.FORBIDDEN])
    def test_read_refuses_after_timeouts_when_the_last_probe_answer_was_a_denial(
        self, grant_venue: FakeVenue, status: int
    ) -> None:
        with patch("teatree.forge_client.pool.api.get", side_effect=_bot_reads):
            resolve(PROJECT, Action.READ)
        with _gitlab_answers(status), _later(61), pytest.raises(Refusal):
            resolve(PROJECT, Action.READ)
        calls: list[str] = []
        with _counted_silence(calls), _later(61 + 301 + 1), pytest.raises(Refusal, match=r"^capability_missing:"):
            resolve(PROJECT, Action.READ)
        assert len([call for call in calls if "personal_access_tokens" not in call]) == 2
        assert not CapabilityFact.objects.get().capable

    @pytest.mark.django_db
    def test_read_timeouts_record_nothing_and_keep_the_last_capable_answer(self, grant_venue: FakeVenue) -> None:
        with patch("teatree.forge_client.pool.api.get", side_effect=_bot_reads):
            resolve(PROJECT, Action.READ)
        before = model_to_dict(CapabilityFact.objects.get())
        with patch("teatree.forge_client.pool.api.get", side_effect=httpx.ConnectError(SLOW)), _later(61):
            assert resolve(PROJECT, Action.READ).kind is Kind.BOT_ACCOUNT
        with _gitlab_silent(), _later(122):
            assert resolve(PROJECT, Action.READ).kind is Kind.BOT_ACCOUNT
        assert model_to_dict(CapabilityFact.objects.get()) == before

    @pytest.mark.django_db
    def test_read_a_successful_probe_after_a_denial_restores_the_bot(self, grant_venue: FakeVenue) -> None:
        with _gitlab_answers(httpx.codes.UNAUTHORIZED), pytest.raises(Refusal):
            resolve(PROJECT, Action.READ)
        with patch("teatree.forge_client.pool.api.get", side_effect=_bot_reads), _later(302):
            assert resolve(PROJECT, Action.READ).reason == "access level 20"
        assert CapabilityFact.objects.get().capable
        with _gitlab_silent(), _later(302 + 61):
            identity = resolve(PROJECT, Action.READ)
        assert identity.kind is Kind.BOT_ACCOUNT
        assert "last measured" in identity.reason

    @pytest.mark.django_db
    def test_read_of_a_project_the_bot_cannot_see_does_not_ask_for_the_owner_token(
        self, grant_venue: FakeVenue
    ) -> None:
        grant_venue.drop("gitlab/user/operator/token")
        backend = Mock(user_token="")
        backend.post_message.return_value = {"ok": True, "ts": "1.0"}
        with (
            patch("teatree.forge_client.pool.api.get", side_effect=answer),
            patch("teatree.forge_writes.log_line.messaging_from_overlay", return_value=backend),
            pytest.raises(Refusal, match=r"^capability_missing:") as caught,
        ):
            resolve(PROJECT, Action.READ)
        assert caught.value.missing == "the project does not exist or the factory bot cannot see it"
        assert "give factory-bot Reporter" in caught.value.remedy
        row = ForgeWrite.objects.get(kind="capability_missing")
        sent = backend.post_message.call_args.kwargs["text"]
        assert row.reason == str(caught.value)
        assert "gitlab/user/" not in row.reason + sent

    @pytest.mark.django_db
    def test_absent_bot_entry_can_still_use_the_user_store(self, grant_venue: FakeVenue) -> None:
        grant_venue.drop(overlay_settings.GITLAB_FACTORY_BOT_TOKEN_PASS_KEY)
        identity = resolve(PROJECT, Action.GIT_PUSH)
        assert identity.credential().env()["FACTORY_GITLAB_PUSH_TOKEN"] == CANARY
        assert ForgeWrite.objects.filter(kind="capability_grant").count() == 1

    @pytest.mark.django_db
    @pytest.mark.parametrize("writer_ready", [False, True])
    def test_automatic_mr_write_is_held_and_requests_bot_access(
        self, grant_venue: FakeVenue, *, writer_ready: bool
    ) -> None:
        backend = Mock(user_token="")
        backend.post_message.return_value = {"ok": True, "ts": "1.0"}
        relay = ForgeWriterRelay("/tmp/example-writer") if writer_ready else None
        with (
            patch.object(ForgeWriterRelay, "for_venue", return_value=relay),
            patch.object(
                ForgeWriterRelay,
                "health",
                return_value={
                    "user_fallback": {
                        "fingerprint": fingerprint(CANARY),
                        "handle": "operator",
                        "projects": [RULED],
                        "until": "2099-01-01",
                        "problem": "",
                    }
                },
            ) as health,
            patch.object(ForgeWriterRelay, "_post") as send,
            patch("teatree.forge_writes.log_line.messaging_from_overlay", return_value=backend),
            pytest.raises(Refusal, match=r"^capability_missing:") as caught,
        ):
            resolve(RULED, Action.MR_WRITE)
        assert (
            caught.value.missing
            == "a product repository's merge request is opened only by a push in the admin's name, never over the API"
        )
        assert caught.value.remedy == "held: the ship push of the branch opens its merge request in the admin's name"
        row = ForgeWrite.objects.get(kind="capability_missing")
        assert (row.project_path, row.run_id, row.status, row.reason) == (
            RULED,
            "example-task",
            ForgeWrite.Status.REFUSED,
            str(caught.value),
        )
        assert not ForgeWrite.objects.filter(kind="capability_grant").exists()
        backend.post_message.assert_called_once()
        sent = backend.post_message.call_args.kwargs
        assert sent["channel"] == WriteLimits.current().log_destination
        assert row.reason in sent["text"]
        health.assert_not_called()
        send.assert_not_called()

    @pytest.mark.django_db
    def test_held_mr_write_still_allows_a_recorded_push_on_the_same_repository(self, grant_venue: FakeVenue) -> None:
        with (
            patch("teatree.forge_writes.log_line.post_text", return_value=True),
            pytest.raises(Refusal, match="held: the ship push of the branch opens"),
        ):
            resolve(RULED, Action.MR_WRITE)
        identity = resolve(RULED, Action.GIT_PUSH)
        assert identity.kind is Kind.USER_FALLBACK
        assert identity.credential().env()["FACTORY_GITLAB_PUSH_TOKEN"] == CANARY
        row = ForgeWrite.objects.get(kind="capability_grant")
        assert row.project_path == RULED
        assert json.loads(row.reason)["action"] == Action.GIT_PUSH
        assert row.fingerprint == fingerprint(CANARY)
        assert ForgeWrite.objects.filter(kind="capability_missing").count() == 1

    @pytest.mark.django_db
    def test_mr_write_with_an_active_exception_is_still_held(self, grant_venue: FakeVenue) -> None:
        until = timezone.now().date() + timedelta(days=2)
        ConfigSetting.objects.set_value(
            "overlays",
            {
                "t3-teatree": {
                    "forge_identity_exceptions": [
                        {
                            "repo": RULED,
                            "actions": ["mr_write"],
                            "until": until.isoformat(),
                            "granted_by": "operator",
                            "reason": "example temporary lane",
                            "ref": "example authorization",
                        }
                    ]
                }
            },
        )
        with (
            patch("teatree.forge_writes.log_line.post_text", return_value=True),
            patch.object(ForgeWriterRelay, "health") as health,
            patch("teatree.forge_identity.ladder.read_entry") as read,
            pytest.raises(Refusal, match="held: the ship push of the branch opens"),
        ):
            resolve(RULED, Action.MR_WRITE)
        read.assert_not_called()
        health.assert_not_called()
        assert ForgeWrite.objects.filter(kind="capability_missing").count() == 1
        assert not ForgeWrite.objects.filter(kind="capability_grant").exists()

    @pytest.mark.django_db
    @pytest.mark.parametrize("status", [401, 403, 503])
    def test_unusable_bot_falls_through_to_a_verified_user(self, grant_venue: FakeVenue, status: int) -> None:
        def bot_unavailable(url: str, **kwargs: object) -> httpx.Response:
            response = answer(url, **kwargs)
            if kwargs["headers"]["PRIVATE-TOKEN"] == BOT:
                return httpx.Response(status, request=response.request)
            return response

        with patch("teatree.forge_client.pool.api.get", side_effect=bot_unavailable):
            identity = resolve(PROJECT, Action.GIT_PUSH)
        assert identity.kind is Kind.USER_FALLBACK
        assert identity.fingerprint == fingerprint(CANARY)
        assert ForgeWrite.objects.get(kind="capability_grant").fingerprint == fingerprint(CANARY)

    @pytest.mark.django_db
    @pytest.mark.parametrize("entry", ["tok\0en", "   ", f"{CANARY}\nsecond line", ""])
    def test_a_user_entry_the_save_path_refuses_is_refused_on_the_ladder_read(
        self, grant_venue: FakeVenue, entry: str
    ) -> None:
        with pytest.raises(SecretValueError):
            one_line_value(entry)

        with (
            patch("teatree.forge_client.pool.api.get", side_effect=_bot_unavailable),
            patch("teatree.forge_identity.ladder.read_entry", return_value=entry),
            pytest.raises(Refusal, match="is missing or malformed"),
        ):
            resolve(PROJECT, Action.GIT_PUSH)

    @pytest.mark.django_db
    def test_a_user_entry_with_one_trailing_newline_is_read_without_it(self, grant_venue: FakeVenue) -> None:
        with (
            patch("teatree.forge_client.pool.api.get", side_effect=_bot_unavailable),
            patch("teatree.forge_identity.ladder.read_entry", return_value=f"{CANARY}\n"),
        ):
            identity = resolve(PROJECT, Action.GIT_PUSH)

        assert identity.kind is Kind.USER_FALLBACK
        assert identity.credential().env()["FACTORY_GITLAB_PUSH_TOKEN"] == CANARY

    @pytest.mark.django_db
    @pytest.mark.parametrize("action", [Action.READ, Action.HOOK_CLONE])
    def test_read_grant_uses_the_user_token_when_the_bot_cannot_serve(
        self, grant_venue: FakeVenue, action: Action
    ) -> None:
        grant_venue.hold("gitlab/user/operator/token", CANARY)

        def reading(url: str, **kwargs: object) -> httpx.Response:
            response = answer(url, **kwargs)
            data = response.json()
            if "personal_access_tokens/self" in url:
                data["scopes"] = ["read_repository"]
            if "members/all/" in url:
                data["access_level"] = 20
            return httpx.Response(response.status_code, json=data, request=response.request)

        with patch("teatree.forge_client.pool.api.get", side_effect=reading):
            identity = resolve(PROJECT, action)
        assert identity.kind is Kind.USER_FALLBACK
        assert identity.credential().env()["FACTORY_GITLAB_PUSH_TOKEN"] == CANARY
        assert ForgeWrite.objects.get(kind="capability_grant").fingerprint == fingerprint(CANARY)

    @pytest.mark.django_db
    def test_factory_repo_hook_clone_without_a_bot_token_uses_the_recorded_read_fallback(
        self, grant_venue: FakeVenue
    ) -> None:
        grant_venue.hold("gitlab/user/operator/token", CANARY)

        def reading(url: str, **kwargs: object) -> httpx.Response:
            response = answer(url, **kwargs)
            data = response.json()
            if "personal_access_tokens/self" in url:
                data["scopes"] = ["read_repository"]
            if "members/all/" in url:
                data["access_level"] = 20
            return httpx.Response(response.status_code, json=data, request=response.request)

        with (
            patch("teatree.forge_identity.ladder.bot_credential", return_value=BotCredential("")),
            patch("teatree.forge_client.pool.api.get", side_effect=reading),
        ):
            identity = resolve(FACTORY_REPO, Action.HOOK_CLONE)
        assert identity.kind is Kind.USER_FALLBACK
        assert identity.fingerprint == fingerprint(CANARY)
        assert ForgeWrite.objects.get(kind="capability_grant").project_path == FACTORY_REPO

    @pytest.mark.django_db
    def test_factory_repo_hook_clone_with_no_credential_anywhere_records_an_access_request(
        self, grant_venue: FakeVenue
    ) -> None:
        with (
            patch("teatree.forge_identity.ladder.bot_credential", return_value=BotCredential("")),
            patch("teatree.forge_identity.ladder.read_entry", return_value=""),
            patch("teatree.forge_writes.log_line.post_text", return_value=True),
            pytest.raises(Refusal, match="capability_missing"),
        ):
            resolve(FACTORY_REPO, Action.HOOK_CLONE)
        assert ForgeWrite.objects.filter(kind="capability_missing", project_path=FACTORY_REPO).count() == 1
        assert not ForgeWrite.objects.filter(kind="capability_grant").exists()

    @pytest.mark.django_db
    @pytest.mark.parametrize("action", [Action.READ, Action.HOOK_CLONE, Action.GIT_PUSH])
    @pytest.mark.parametrize("reply", ["below", "absent", "denied", "unavailable", "malformed"])
    def test_unserved_repository_action_records_and_sends_a_request(
        self, grant_venue: FakeVenue, action: Action, reply: str
    ) -> None:
        grant_venue.hold("gitlab/user/operator/token", CANARY)

        def responding(url: str, **kwargs: object) -> httpx.Response:
            response = answer(url, **kwargs)
            data, status = response.json(), response.status_code
            if "personal_access_tokens/self" in url and action is not Action.GIT_PUSH:
                data["scopes"] = ["read_repository"]
            if "members/all/" in url and kwargs["headers"]["PRIVATE-TOKEN"] == CANARY:
                status = {"absent": 404, "denied": 403, "unavailable": 503}.get(reply, 200)
                data = {} if reply == "malformed" else {"access_level": 29 if action is Action.GIT_PUSH else 19}
            return httpx.Response(status, json=data, request=response.request)

        backend = Mock(user_token="")
        backend.post_message.return_value = {"ok": True, "ts": "1.0"}
        with (
            patch("teatree.forge_client.pool.api.get", side_effect=responding),
            patch("teatree.forge_writes.log_line.messaging_from_overlay", return_value=backend),
            pytest.raises(Refusal, match=r"^capability_missing:") as caught,
        ):
            resolve(PROJECT, action)
        row = ForgeWrite.objects.get(kind="capability_missing")
        assert row.reason == str(caught.value)
        assert "store gitlab/user/operator/token" in caught.value.remedy
        assert not ForgeWrite.objects.filter(kind="capability_grant").exists()
        backend.post_message.assert_called_once()
        sent = backend.post_message.call_args.kwargs
        assert sent["channel"] == WriteLimits.current().log_destination
        assert row.reason in sent["text"]
        assert CANARY not in row.reason + sent["text"]

    @pytest.mark.django_db
    @pytest.mark.parametrize("action", [Action.READ, Action.HOOK_CLONE, Action.GIT_PUSH])
    @pytest.mark.parametrize(
        "reply", ["expired", "revoked", "inactive", "rejected", "unreadable", "malformed", "account", "narrow"]
    )
    def test_unserved_entry_records_and_sends_a_request(
        self, grant_venue: FakeVenue, action: Action, reply: str
    ) -> None:
        grant_venue.hold("gitlab/user/operator/token", CANARY)

        def responding(url: str, **kwargs: object) -> httpx.Response:
            response = answer(url, **kwargs)
            data, status = response.json(), response.status_code
            if "personal_access_tokens/self" in url:
                scope = "write_repository" if action is Action.GIT_PUSH else "read_repository"
                data["scopes"] = [scope]
                if reply == "unreadable":
                    raise httpx.ReadTimeout
                status = 401 if reply == "rejected" else status
                data.update(
                    {
                        "expired": {"expires_at": "2000-01-01"},
                        "revoked": {"revoked": True},
                        "inactive": {"active": False},
                        "malformed": {"expires_at": "example-invalid"},
                        "narrow": {"scopes": ["read_api"]},
                    }.get(reply, {})
                )
            if url.endswith("/user") and reply == "account":
                data["username"] = "example-other"
            return httpx.Response(status, json=data, request=response.request)

        backend = Mock(user_token="")
        backend.post_message.return_value = {"ok": True, "ts": "1.0"}
        with (
            patch("teatree.forge_client.pool.api.get", side_effect=responding),
            patch("teatree.forge_writes.log_line.messaging_from_overlay", return_value=backend),
            pytest.raises(Refusal, match=r"^capability_missing:") as caught,
        ):
            resolve(PROJECT, action)
        row = ForgeWrite.objects.get(kind="capability_missing")
        assert row.reason == str(caught.value)
        assert "store gitlab/user/operator/token" in caught.value.remedy
        assert not ForgeWrite.objects.filter(kind="capability_grant").exists()
        backend.post_message.assert_called_once()
        sent = backend.post_message.call_args.kwargs
        assert sent["channel"] == WriteLimits.current().log_destination
        assert row.reason in sent["text"]
        assert CANARY not in row.reason + sent["text"]

    @pytest.mark.django_db
    def test_missing_store_entry_writes_and_sends_its_own_request(self, grant_venue: FakeVenue) -> None:
        grant_venue.empty()
        backend = Mock(user_token="")
        backend.post_message.return_value = {"ok": True, "ts": "1.0"}
        with (
            patch("teatree.forge_writes.log_line.messaging_from_overlay", return_value=backend),
            pytest.raises(Refusal, match=r"^capability_missing:") as caught,
        ):
            resolve(PROJECT, Action.GIT_PUSH)
        row = ForgeWrite.objects.get(kind="capability_missing")
        assert row.reason == str(caught.value)
        assert "store gitlab/user/operator/token" in caught.value.remedy
        backend.post_message.assert_called_once()
        sent = backend.post_message.call_args.kwargs
        assert sent["channel"] == WriteLimits.current().log_destination
        assert row.reason in sent["text"]
        assert not DeferredQuestion.objects.exists()
        assert not EscalationRequest.objects.exists()
        assert not BotPing.objects.exists()

    @pytest.mark.django_db
    @pytest.mark.parametrize("source", ["task", "run", "role"])
    def test_grants_attribute_the_environment_or_process_role(
        self, grant_venue: FakeVenue, monkeypatch: pytest.MonkeyPatch, source: str
    ) -> None:
        for name in (RUN_TASK_ENV, "CLAUDE_CODE_SESSION_ID", "T3_LOOP_SESSION_ID"):
            monkeypatch.delenv(name, raising=False)
        expected = "worker"
        if source == "task":
            monkeypatch.setenv(RUN_TASK_ENV, "task-example")
            expected = "task-example"
        elif source == "run":
            monkeypatch.setenv("T3_LOOP_SESSION_ID", "run-example")
            expected = "run-example"
        resolve(PROJECT, Action.GIT_PUSH)
        assert ForgeWrite.objects.get(kind="capability_grant").run_id == expected

    @pytest.mark.django_db
    def test_undelivered_access_request_remains_in_the_factory_outbox(self, grant_venue: FakeVenue) -> None:
        grant_venue.empty()
        with (
            patch("teatree.forge_writes.log_line.post_text", return_value=False),
            pytest.raises(Refusal),
        ):
            resolve(PROJECT, Action.GIT_PUSH)
        assert ForgeWrite.objects.unlogged().get().kind == "capability_missing"
        assert not DeferredQuestion.objects.exists()
        assert not EscalationRequest.objects.exists()

    @pytest.mark.django_db
    def test_access_request_keeps_its_failure_kind_when_notification_setup_fails(self, grant_venue: FakeVenue) -> None:
        grant_venue.empty()
        with (
            patch.object(WriteLimits, "current", side_effect=ImproperlyConfigured("example")),
            pytest.raises(Refusal, match=r"^capability_missing:"),
        ):
            resolve(PROJECT, Action.GIT_PUSH)
        assert ForgeWrite.objects.unlogged().get().kind == "capability_missing"

    @pytest.mark.django_db
    def test_mr_without_a_writer_entry_records_an_access_request(self, grant_venue: FakeVenue) -> None:
        with (
            patch.object(ForgeWriterRelay, "for_venue", return_value=None),
            patch("teatree.forge_writes.log_line.post_text", return_value=True),
            pytest.raises(Refusal, match="held: the ship push of the branch opens"),
        ):
            resolve(RULED, Action.MR_WRITE)
        assert ForgeWrite.objects.filter(kind="capability_missing").count() == 1
        assert "the ship push of the branch opens its merge request" in (
            ForgeWrite.objects.get(kind="capability_missing").reason
        )
        assert not ForgeWrite.objects.filter(kind="capability_grant").exists()

    @pytest.mark.django_db
    def test_canary_log_surface_records_a_structured_grant(
        self, grant_venue: FakeVenue, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level("INFO", logger="teatree.forge_identity.grants"):
            resolve(PROJECT, Action.GIT_PUSH)
        records = [record for record in caplog.records if record.name == "teatree.forge_identity.grants"]
        assert len(records) == 1
        payload = json.loads(records[0].getMessage())
        assert payload["fingerprint"] == fingerprint(CANARY)
        assert payload["who"] == "example-task"
        assert CANARY not in caplog.text

    @pytest.mark.django_db
    def test_canary_ledger_surface_records_the_chosen_identity(self, grant_venue: FakeVenue) -> None:
        with (
            patch("teatree.utils.repo_argument.git_read", return_value=f"https://gitlab.com/{PROJECT}.git"),
            patch("teatree.forge_writes.log_line.post_text", return_value=True),
        ):
            push_lane("/fixture", "gitlab")
        rows = json.dumps(list(ForgeWrite.objects.values()), default=str)
        assert ForgeWrite.objects.filter(kind="git_push", fingerprint=fingerprint(CANARY)).exists()
        assert CANARY not in rows
        assert fingerprint(CANARY) in rows

    @pytest.mark.django_db
    def test_canary_channel_surface_carries_the_chosen_fingerprint(self, grant_venue: FakeVenue) -> None:
        backend = Mock(user_token="")
        backend.post_message.return_value = {"ok": True, "ts": "1.0"}
        with (
            patch("teatree.utils.repo_argument.git_read", return_value=f"https://gitlab.com/{PROJECT}.git"),
            patch("teatree.forge_writes.log_line.messaging_from_overlay", return_value=backend),
        ):
            push_lane("/fixture", "gitlab")
        backend.post_message.assert_called_once()
        line = backend.post_message.call_args.kwargs["text"]
        assert CANARY not in line
        assert fingerprint(CANARY) in line

    @pytest.mark.django_db
    def test_canary_grant_surface_stores_only_the_fingerprint(self, grant_venue: FakeVenue) -> None:
        resolve(PROJECT, Action.GIT_PUSH)
        row = ForgeWrite.objects.get(kind="capability_grant")
        payload = json.dumps(model_to_dict(row), default=str)
        assert CANARY not in payload
        assert fingerprint(CANARY) in payload

    @pytest.mark.django_db
    def test_canary_login_argument_surface_has_no_value(self, grant_venue: FakeVenue, tmp_path: Path) -> None:
        grant_venue.hold("gitlab/pat", CANARY)
        with (
            patch("teatree.forge_identity.forge_auth.run_checked") as checked,
            patch(
                "teatree.forge_identity.forge_auth.run_allowed_to_fail",
                return_value=subprocess.CompletedProcess([], 0, ""),
            ) as allowed,
        ):
            assert ForgeLogin(tmp_path).materialise()
        argv = [call.args[0] for runner in (checked, allowed) for call in runner.call_args_list]
        assert argv
        assert CANARY not in json.dumps(argv)
        assert (tmp_path / ".config/glab-cli/config.yml").is_file()

    @pytest.mark.django_db
    def test_canary_health_surface_carries_only_the_fingerprint(self, grant_venue: FakeVenue, rf: object) -> None:
        store = BotTokenStore(fetch=lambda: CANARY, clock=lambda: 0.0)
        store._loaded = tokens_module._Loaded(CANARY, 1, "factory-bot", ("api",), 0.0)
        with (
            patch("teatree.forge_writer.views.bot_tokens", return_value=store),
            patch("teatree.forge_writer.views.user_tokens", return_value=UserFallbackStore(fetch=lambda: "{}")),
            patch("teatree.forge_writer.views._guard_state", return_value=("", "", {})),
        ):
            response = health(rf.get("/v1/health"))
        payload = json.loads(response.content)
        assert payload["fingerprint"] == fingerprint(CANARY)
        assert CANARY.encode() not in response.content
