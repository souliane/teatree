"""The writer's token store: the bot's token is read here, held in memory, and never published."""

import hashlib
import json
import os
import stat
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from teatree.forge_writer.secret_fetch import SecretUnreadableError
from teatree.forge_writer.tokens import BotTokenStore, fetch_from_secret_manager
from teatree.seam_default import overlay_settings
from teatree.utils.forge import GITLAB_API_URL
from teatree.utils.run import run_bounded_group
from tests._forge_writer_kit import Clock, GatedSecret, wait_until

PRODUCT = "example-group/example-product"
FRONTEND = "example-group/example-client"
ENCODED_PRODUCT = "example-group%2Fexample-product"
BOT_TOKEN = "bot-token-canary"
BOT_ACCOUNT = "factory-bot"
GCLOUD_REFUSED = "gcloud exited 1"
NO_ROUTE = "no route"
IDLE_CLOSED = "server closed the idle connection"


class Forge:
    """GitLab as the store sees it: the bot's account and scopes, and its role on each project."""

    def __init__(
        self, ids: dict[str, int], levels: dict[str, int] | None = None, scopes: tuple[str, ...] = ("api",)
    ) -> None:
        self.ids = ids
        self.levels = levels or {}
        self.scopes = scopes
        self.requests: list[tuple[str, str]] = []
        self.unreachable = False
        self.fail_gets = 0
        self.on_get: Callable[[], None] | None = None

    def get(self, url: str, *, headers: dict[str, str], **_: object) -> httpx.Response:
        request = httpx.Request("GET", url)
        self.requests.append((url, headers["PRIVATE-TOKEN"]))
        if self.on_get:
            self.on_get()
        if self.fail_gets:
            self.fail_gets -= 1
            raise httpx.ReadError(IDLE_CLOSED, request=request)
        if self.unreachable:
            raise httpx.ConnectError(NO_ROUTE, request=request)
        if url.endswith("/personal_access_tokens/self"):
            return httpx.Response(200, json={"scopes": list(self.scopes), "user_id": 777}, request=request)
        if url.endswith("/user"):
            return httpx.Response(200, json={"id": 777, "username": BOT_ACCOUNT}, request=request)
        if "/members/all/" in url:
            path = url.split("/projects/", 1)[1].split("/members/")[0].replace("%2F", "/")
            return httpx.Response(200, json={"access_level": self.levels.get(path, 30)}, request=request)
        ref = url.rsplit("/projects/", 1)[1].replace("%2F", "/")
        by_id = {known: path for path, known in self.ids.items()}
        path = by_id.get(int(ref)) if ref.isdecimal() else ref
        if path not in self.ids:
            return httpx.Response(404, json={"message": "404 Project Not Found"}, request=request)
        return httpx.Response(200, json={"id": self.ids[path], "path_with_namespace": path}, request=request)

    def asked(self, suffix: str) -> int:
        return sum(1 for url, _ in self.requests if url.endswith(suffix))


def _store(
    secret: str | Callable[[], str] = BOT_TOKEN, forge: Forge | None = None, clock: Clock | None = None
) -> tuple[BotTokenStore, Forge, Clock]:
    forge = forge or Forge({PRODUCT: 1001, FRONTEND: 1002})
    clock = clock or Clock()
    fetch = secret if callable(secret) else (lambda: secret)
    return BotTokenStore(fetch=fetch, api=GITLAB_API_URL, clock=clock), forge, clock


class TestServingTheBotsToken:
    def test_every_project_where_the_bot_is_reporter_or_above_gets_the_one_token_by_path_and_by_id(self) -> None:
        store, forge, _ = _store()
        with patch("teatree.forge_client.pool.api.get", forge.get):
            store.load()
            served = [store.token_for(ENCODED_PRODUCT), store.token_for("1001"), store.token_for("1002")]

        assert served == [BOT_TOKEN] * 3
        assert store.path_for("1002") == FRONTEND
        assert store.path_for(ENCODED_PRODUCT) == PRODUCT

    @pytest.mark.parametrize("level", [20, 30, 40, 50])
    def test_reporter_and_above_is_served(self, level: int) -> None:
        store, forge, _ = _store(forge=Forge({PRODUCT: 1001}, {PRODUCT: level}))
        with patch("teatree.forge_client.pool.api.get", forge.get):
            store.load()
            assert store.token_for(ENCODED_PRODUCT) == BOT_TOKEN

    @pytest.mark.parametrize("level", [0, 10])
    def test_below_reporter_is_refused_naming_the_level_and_the_project_is_not_listed(self, level: int) -> None:
        store, forge, _ = _store(forge=Forge({PRODUCT: 1001}, {PRODUCT: level}))
        with patch("teatree.forge_client.pool.api.get", forge.get):
            store.load()
            served = store.token_for(ENCODED_PRODUCT)
            reason = store.refusal_reason(ENCODED_PRODUCT)

        assert served == ""
        assert reason == f"the bot ({BOT_ACCOUNT}) is level {level} on {ENCODED_PRODUCT}, below Reporter (20)"
        assert store.health()["projects"] == []

    def test_a_project_gitlab_does_not_show_the_bot_and_an_id_nobody_knows_get_nothing(self) -> None:
        store, forge, _ = _store()
        with patch("teatree.forge_client.pool.api.get", forge.get):
            store.load()
            assert store.token_for("example-group%2Fsomething-else") == ""
            assert store.token_for("9999") == ""
            assert store.path_for("9999") == ""
            assert store.refusal_reason("9999") == f"the bot's ({BOT_ACCOUNT}) membership of 9999 could not be read"

    def test_a_membership_that_cannot_be_read_is_refused_never_guessed(self) -> None:
        store, forge, _ = _store()
        with patch("teatree.forge_client.pool.api.get", forge.get):
            store.load()
            forge.unreachable = True
            assert store.token_for(ENCODED_PRODUCT) == ""

    def test_the_account_scopes_and_projects_are_learnt_with_the_bots_own_token_on_the_pinned_api(self) -> None:
        store, forge, _ = _store()
        with (
            patch("teatree.forge_client.pool.api.get", forge.get),
            patch.object(overlay_settings, "GITLAB_URL", "https://evil.example/api/v4"),
        ):
            store.load()
            store.token_for(ENCODED_PRODUCT)

        assert sorted(forge.requests) == sorted(
            [
                (f"{GITLAB_API_URL}/user", BOT_TOKEN),
                (f"{GITLAB_API_URL}/personal_access_tokens/self", BOT_TOKEN),
                (f"{GITLAB_API_URL}/projects/{ENCODED_PRODUCT}", BOT_TOKEN),
                (f"{GITLAB_API_URL}/projects/{ENCODED_PRODUCT}/members/all/777", BOT_TOKEN),
            ]
        )


class TestHowLongAMembershipIsKept:
    def test_a_reporter_or_above_is_kept_for_a_minute_then_measured_again(self) -> None:
        store, forge, clock = _store()
        with patch("teatree.forge_client.pool.api.get", forge.get):
            store.load()
            store.token_for(ENCODED_PRODUCT)
            clock.now += 59
            store.token_for(ENCODED_PRODUCT)
            kept = forge.asked("/members/all/777")
            clock.now += 2
            store.token_for(ENCODED_PRODUCT)

        assert (kept, forge.asked("/members/all/777")) == (1, 2)

    def test_a_level_below_reporter_is_kept_for_five_minutes(self) -> None:
        store, forge, clock = _store(forge=Forge({PRODUCT: 1001}, {PRODUCT: 10}))
        with patch("teatree.forge_client.pool.api.get", forge.get):
            store.load()
            store.token_for(ENCODED_PRODUCT)
            clock.now += 299
            store.token_for(ENCODED_PRODUCT)
            kept = forge.asked("/members/all/777")
            clock.now += 2
            store.token_for(ENCODED_PRODUCT)

        assert (kept, forge.asked("/members/all/777")) == (1, 2)

    def test_an_answer_that_could_not_be_read_is_asked_again_after_ten_seconds(self) -> None:
        store, forge, clock = _store()
        with patch("teatree.forge_client.pool.api.get", forge.get):
            store.load()
            forge.unreachable = True
            store.token_for(ENCODED_PRODUCT)
            forge.unreachable = False
            immediate = store.token_for(ENCODED_PRODUCT)
            clock.now += 11
            later = store.token_for(ENCODED_PRODUCT)

        assert (immediate, later) == ("", BOT_TOKEN)


class TestAMembershipLookupThatOutlivesARefresh:
    def test_it_does_not_fill_the_cache_of_the_token_that_replaced_the_one_it_measured_with(self) -> None:
        secrets = [BOT_TOKEN, "glpat-rotated"]
        store, forge, _ = _store(lambda: secrets.pop(0) if len(secrets) > 1 else secrets[0])
        measure = store._measure

        def a_refresh_lands_midway(*args: object) -> object:
            store.load()
            return measure(*args)

        with patch("teatree.forge_client.pool.api.get", forge.get):
            store.load()
            with patch.object(store, "_measure", a_refresh_lands_midway):
                served = store.token_for(ENCODED_PRODUCT)

            assert served == BOT_TOKEN
            assert store.health()["projects"] == []
            assert store.token_for(ENCODED_PRODUCT) == "glpat-rotated"


class TestTheFirstLookupAfterAnIdleSpell:
    def test_a_transport_error_on_the_first_try_is_retried_at_once_and_the_token_is_served(self) -> None:
        store, forge, _ = _store()
        with patch("teatree.forge_client.pool.api.get", forge.get):
            store.load()
            forge.fail_gets = 1
            served = store.token_for(ENCODED_PRODUCT)

        assert served == BOT_TOKEN
        assert forge.asked(f"/projects/{ENCODED_PRODUCT}") == 2

    def test_two_failed_tries_refuse_by_name_and_are_asked_again_after_ten_seconds(self) -> None:
        store, forge, clock = _store()
        with patch("teatree.forge_client.pool.api.get", forge.get):
            store.load()
            forge.fail_gets = 2
            refused = store.token_for(ENCODED_PRODUCT)
            reason = store.refusal_reason(ENCODED_PRODUCT)
            clock.now += 11
            later = store.token_for(ENCODED_PRODUCT)

        assert (refused, later) == ("", BOT_TOKEN)
        assert "could not be read" in reason

    def test_the_ten_seconds_run_from_the_end_of_a_slow_failed_lookup_not_from_its_start(self) -> None:
        store, forge, clock = _store()
        forge.on_get = lambda: setattr(clock, "now", clock.now + 6)
        with patch("teatree.forge_client.pool.api.get", forge.get):
            store.load()
            forge.fail_gets = 2
            store.token_for(ENCODED_PRODUCT)
            asked = len(forge.requests)
            store.refusal_reason(ENCODED_PRODUCT)

        assert len(forge.requests) == asked

    def test_a_refusal_never_measures_again_so_its_text_cannot_contradict_the_decision(self) -> None:
        store, forge, _ = _store()
        with patch("teatree.forge_client.pool.api.get", forge.get):
            store.load()
            forge.fail_gets = 2
            store.token_for(ENCODED_PRODUCT)
            asked = len(forge.requests)
            store.refusal_reason(ENCODED_PRODUCT)

        assert len(forge.requests) == asked


class TestWhatTheWriterPublishes:
    def test_health_names_the_account_scopes_fingerprint_and_measured_projects_and_never_the_token(self) -> None:
        store, forge, _ = _store(forge=Forge({PRODUCT: 1001, FRONTEND: 1002}, scopes=("api", "write_repository")))
        with patch("teatree.forge_client.pool.api.get", forge.get):
            store.load()
            store.token_for("1001")
            store.token_for(ENCODED_PRODUCT)
            health = store.health()

        assert health == {
            "readable": True,
            "problem": "",
            "error_class": "",
            "account": BOT_ACCOUNT,
            "fingerprint": hashlib.sha256(BOT_TOKEN.encode()).hexdigest()[:8],
            "scopes": ["api", "write_repository"],
            "projects": [PRODUCT],
        }
        assert BOT_TOKEN not in json.dumps(health)

    def test_a_project_below_reporter_is_not_listed(self) -> None:
        store, forge, _ = _store(forge=Forge({PRODUCT: 1001, FRONTEND: 1002}, {FRONTEND: 10}))
        with patch("teatree.forge_client.pool.api.get", forge.get):
            store.load()
            store.token_for("1001")
            store.token_for("1002")

        assert store.health()["projects"] == [PRODUCT]


class TestScopesGitLabCannotReport:
    def test_the_token_is_still_served_and_health_shows_no_scopes(self) -> None:
        store, forge, _ = _store()
        real_get = forge.get

        def get(url: str, *, headers: dict[str, str], **kwargs: object) -> httpx.Response:
            if url.endswith("/personal_access_tokens/self"):
                return httpx.Response(503, json={}, request=httpx.Request("GET", url))
            return real_get(url, headers=headers, **kwargs)

        with patch("teatree.forge_client.pool.api.get", get):
            store.load()
            served = store.token_for(ENCODED_PRODUCT)

        assert served == BOT_TOKEN
        assert store.health()["scopes"] == []
        assert store.health()["readable"] is True


class TestTheSecretIsNotThere:
    @pytest.mark.parametrize("error_class", ["permission_denied", "not_found", "no_credential", "unavailable"])
    def test_an_unreadable_secret_boots_a_writer_that_refuses_every_project_and_names_the_class(
        self, error_class: str
    ) -> None:
        def unreadable() -> str:
            message = f"{GCLOUD_REFUSED} ({error_class})"
            raise SecretUnreadableError(message, error_class)

        store, forge, _ = _store(unreadable)
        with patch("teatree.forge_client.pool.api.get", forge.get):
            store.load()
            served = store.token_for(ENCODED_PRODUCT)
            health = store.health()
            reason = store.refusal_reason(ENCODED_PRODUCT)

        assert served == ""
        assert (health["readable"], health["error_class"]) == (False, error_class)
        assert error_class in str(health["problem"])
        assert error_class in reason
        assert forge.requests == []

    @pytest.mark.parametrize("secret", ["", "   ", "\n"])
    def test_a_secret_holding_no_token_serves_nothing(self, secret: str) -> None:
        store, forge, _ = _store(secret)
        with patch("teatree.forge_client.pool.api.get", forge.get):
            store.load()
            assert store.token_for(ENCODED_PRODUCT) == ""

        assert store.health()["error_class"] == "empty"
        assert forge.requests == []

    def test_a_token_gitlab_does_not_recognise_serves_nothing_and_says_so(self) -> None:
        store, forge, _ = _store()
        forge.unreachable = True
        with patch("teatree.forge_client.pool.api.get", forge.get):
            store.load()
            assert store.token_for(ENCODED_PRODUCT) == ""

        assert store.health()["error_class"] == "unconfirmed"
        assert store.health()["readable"] is False

    def test_the_token_is_stripped_of_the_newline_gcloud_adds(self) -> None:
        store, forge, _ = _store(f"{BOT_TOKEN}\n")
        with patch("teatree.forge_client.pool.api.get", forge.get):
            store.load()
            assert store.token_for(ENCODED_PRODUCT) == BOT_TOKEN


class TestKeepingTheTokenCurrent:
    def test_a_load_replaces_what_was_held_with_the_secret_as_it_now_is(self) -> None:
        secrets = [BOT_TOKEN, "glpat-rotated"]
        store, forge, _ = _store(lambda: secrets.pop(0))
        with patch("teatree.forge_client.pool.api.get", forge.get):
            store.load()
            before = store.token_for(ENCODED_PRODUCT)
            store.load()
            after = store.token_for(ENCODED_PRODUCT)

        assert (before, after) == (BOT_TOKEN, "glpat-rotated")

    def test_a_secret_that_becomes_unreadable_drops_the_token_instead_of_keeping_the_old_one(self) -> None:
        answers: list[str | None] = [BOT_TOKEN, None]

        def fetch() -> str:
            answer = answers.pop(0)
            if answer is None:
                raise SecretUnreadableError(GCLOUD_REFUSED)
            return answer

        store, forge, _ = _store(fetch)
        with patch("teatree.forge_client.pool.api.get", forge.get):
            store.load()
            assert store.token_for(ENCODED_PRODUCT) == BOT_TOKEN
            store.load()
            assert store.token_for(ENCODED_PRODUCT) == ""

    def test_a_load_that_failed_is_tried_again_after_a_minute_not_after_ten(self) -> None:
        secret = GatedSecret("", BOT_TOKEN)
        store, forge, clock = _store(secret)
        with patch("teatree.forge_client.pool.api.get", forge.get):
            store.load()
            clock.now += 61
            store.token_for(ENCODED_PRODUCT)
            wait_until(lambda: store.token_for(ENCODED_PRODUCT) == BOT_TOKEN)

        assert secret.calls == 2


class TestNothingOnTheRequestPathReadsTheSecret:
    def test_past_its_time_to_live_the_held_token_is_served_while_one_refresh_runs_behind_the_request(self) -> None:
        secret = GatedSecret(BOT_TOKEN, "glpat-rotated")
        store, forge, clock = _store(secret)
        with patch("teatree.forge_client.pool.api.get", forge.get):
            store.load()
            secret.hold()
            clock.now += 601
            served = store.token_for(ENCODED_PRODUCT)
            secret.release()
            wait_until(lambda: store.token_for(ENCODED_PRODUCT) == "glpat-rotated")

        assert served == BOT_TOKEN
        assert secret.calls == 2

    def test_many_requests_past_the_time_to_live_start_one_refresh_between_them(self) -> None:
        secret = GatedSecret(BOT_TOKEN, "glpat-rotated")
        store, forge, clock = _store(secret)
        with patch("teatree.forge_client.pool.api.get", forge.get):
            store.load()
            secret.hold()
            clock.now += 601
            with ThreadPoolExecutor(max_workers=4) as pool:
                served = list(pool.map(lambda _: store.token_for(ENCODED_PRODUCT), range(4)))
            secret.release()
            wait_until(lambda: store.token_for(ENCODED_PRODUCT) == "glpat-rotated")

        assert served == [BOT_TOKEN] * 4
        assert secret.calls == 2

    def test_a_token_is_not_served_past_twice_its_time_to_live_even_when_the_refresh_is_stuck(self) -> None:
        secret = GatedSecret(BOT_TOKEN, "glpat-rotated")
        store, forge, clock = _store(secret)
        with patch("teatree.forge_client.pool.api.get", forge.get):
            store.load()
            secret.hold()
            clock.now += 1199
            held = store.token_for(ENCODED_PRODUCT)
            clock.now += 2
            expired = store.token_for(ENCODED_PRODUCT)
            problem = store.health()["problem"]
            secret.release()
            wait_until(lambda: store.token_for(ENCODED_PRODUCT) == "glpat-rotated")

        assert (held, expired) == (BOT_TOKEN, "")
        assert "too old" in str(problem)

    def test_a_store_nothing_has_loaded_serves_nothing_at_once_and_loads_behind_the_request(self) -> None:
        secret = GatedSecret(BOT_TOKEN)
        store, forge, _ = _store(secret)
        secret.hold()
        with patch("teatree.forge_client.pool.api.get", forge.get):
            before = store.token_for(ENCODED_PRODUCT)
            problem = store.health()["problem"]
            secret.release()
            wait_until(lambda: store.token_for(ENCODED_PRODUCT) == BOT_TOKEN)

        assert before == ""
        assert "not loaded" in str(problem)

    def test_asking_for_a_refresh_reads_the_secret_behind_the_caller_and_serves_the_rotated_token(self) -> None:
        secret = GatedSecret(BOT_TOKEN, "glpat-rotated")
        store, forge, _ = _store(secret)
        with patch("teatree.forge_client.pool.api.get", forge.get):
            store.load()
            secret.hold()
            store.refresh_soon()
            before = store.token_for(ENCODED_PRODUCT)
            secret.release()
            wait_until(lambda: store.token_for(ENCODED_PRODUCT) == "glpat-rotated")

        assert before == BOT_TOKEN


_FAKE_GCLOUD = """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_GCLOUD_LOG"
printf '%s\\n' "${FAKE_GCLOUD_STDERR:-}" >&2
[ -z "${FAKE_GCLOUD_FAILS:-}" ] || exit 7
printf '%s' "$FAKE_GCLOUD_ANSWER"
"""


class TestTheSecretManagerFetch:
    @pytest.fixture(autouse=True)
    def planted_gcloud_runs_for_real(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("teatree.forge_writer.secret_fetch.run_bounded_group", run_bounded_group)

    @staticmethod
    def _gcloud(tmp_path: Path) -> Path:
        script = tmp_path / "bin" / "gcloud"
        script.parent.mkdir()
        script.write_text(_FAKE_GCLOUD, encoding="utf-8")
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        return script.parent

    def _environment(self, tmp_path: Path, extra: dict[str, str]) -> dict[str, str]:
        return {
            "PATH": f"{self._gcloud(tmp_path)}{os.pathsep}{os.environ['PATH']}",
            "FAKE_GCLOUD_LOG": str(tmp_path / "gcloud.log"),
            **extra,
        }

    def test_it_reads_the_bots_secret_in_the_pinned_project_and_returns_the_payload_untouched(
        self, tmp_path: Path
    ) -> None:
        environment = self._environment(
            tmp_path, {"FAKE_GCLOUD_ANSWER": BOT_TOKEN, "FACTORY_SECRET_PROJECT": "a-test-project"}
        )
        with patch.dict("os.environ", environment):
            payload = fetch_from_secret_manager()

        assert payload == BOT_TOKEN
        assert (tmp_path / "gcloud.log").read_text(encoding="utf-8").split() == [
            "secrets",
            "versions",
            "access",
            "latest",
            "--secret=host-factory-gitlab-token",
            "--project=a-test-project",
        ]

    def test_the_secrets_name_can_be_set_for_a_test_secret(self, tmp_path: Path) -> None:
        environment = self._environment(
            tmp_path, {"FAKE_GCLOUD_ANSWER": BOT_TOKEN, "FACTORY_GITLAB_SECRET": "a-test-secret"}
        )
        with patch.dict("os.environ", environment):
            fetch_from_secret_manager()

        assert "--secret=a-test-secret" in (tmp_path / "gcloud.log").read_text(encoding="utf-8").split()

    @pytest.mark.parametrize(
        ("stderr", "error_class"),
        [
            ("ERROR: PERMISSION_DENIED: Permission 'secretmanager.versions.access' denied", "permission_denied"),
            ("ERROR: (gcloud.secrets.versions.access) IAM_PERMISSION_DENIED", "permission_denied"),
            ("ERROR: NOT_FOUND: Secret [projects/1/secrets/x] not found", "not_found"),
            ("ERROR: You do not currently have an active account selected.", "no_credential"),
            ("ERROR: UNAUTHENTICATED: the request does not have valid authentication credentials", "no_credential"),
            ("ERROR: Unable to connect: connection refused", "no_credential"),
            ("ERROR: something nobody has seen before", "unavailable"),
            ("", "unavailable"),
        ],
    )
    def test_a_refused_read_keeps_its_class_and_never_the_commands_output(
        self, tmp_path: Path, stderr: str, error_class: str
    ) -> None:
        environment = self._environment(tmp_path, {"FAKE_GCLOUD_FAILS": "1", "FAKE_GCLOUD_STDERR": stderr})
        with patch.dict("os.environ", environment), pytest.raises(SecretUnreadableError, match="exited 7") as raised:
            fetch_from_secret_manager()

        assert raised.value.error_class == error_class
        assert str(raised.value) == f"gcloud exited 7 ({error_class})"

    def test_a_mounted_secret_is_read_from_its_file_and_gcloud_is_never_asked(self, tmp_path: Path) -> None:
        mount = tmp_path / "mounted"
        mount.mkdir()
        (mount / "host-factory-gitlab-token").write_text(BOT_TOKEN, encoding="utf-8")
        environment = self._environment(
            tmp_path, {"FAKE_GCLOUD_ANSWER": "from-gcloud", "FACTORY_SECRET_DIR": str(mount)}
        )
        with patch.dict("os.environ", environment):
            payload = fetch_from_secret_manager()

        assert payload == BOT_TOKEN
        assert not (tmp_path / "gcloud.log").exists()

    def test_a_secret_the_venue_does_not_mount_is_still_read_with_gcloud(self, tmp_path: Path) -> None:
        mount = tmp_path / "mounted"
        mount.mkdir()
        (mount / "another-secret").write_text("not-the-bot", encoding="utf-8")
        environment = self._environment(tmp_path, {"FAKE_GCLOUD_ANSWER": BOT_TOKEN, "FACTORY_SECRET_DIR": str(mount)})
        with patch.dict("os.environ", environment):
            payload = fetch_from_secret_manager()

        assert payload == BOT_TOKEN
        assert "--secret=host-factory-gitlab-token" in (tmp_path / "gcloud.log").read_text(encoding="utf-8").split()

    def test_a_missing_gcloud_raises(self, tmp_path: Path) -> None:
        with patch.dict("os.environ", {"PATH": str(tmp_path)}), pytest.raises(SecretUnreadableError) as raised:
            fetch_from_secret_manager()

        assert raised.value.error_class == "unavailable"
        assert str(raised.value) == "FileNotFoundError (unavailable)"

    def test_a_store_whose_gcloud_is_missing_names_the_class_in_its_health_problem(self, tmp_path: Path) -> None:
        store = BotTokenStore(api=GITLAB_API_URL)
        with patch.dict("os.environ", {"PATH": str(tmp_path)}):
            store.load()

        health = store.health()
        assert (health["readable"], health["error_class"]) == (False, "unavailable")
        assert "unavailable" in str(health["problem"])
