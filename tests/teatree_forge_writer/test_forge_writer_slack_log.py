"""The writer posts one Slack line per landed or refused write itself, and Slack never decides what a write does."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from teatree.deployment_mode import MODE_SETTING, SLACK_OWNER_DM_ONLY_SETTING
from teatree.forge_writer.ledger import Caller, Ledger
from teatree.forge_writer.limits import WriteLimits
from teatree.forge_writer.relay import ForgeWriterRefusedError, ForgeWriterRelay
from teatree.forge_writer.secret_fetch import SecretUnreadableError
from teatree.forge_writer.slack_log import LOG_CHANNEL_SETTING, SlackLog, fetch_slack_token
from teatree.forge_writer.tokens import BotTokenStore
from tests._followup_forge_kit import WRITE_LOG_CHANNEL_ID
from tests._forge_writer_kit import BOT_ACCOUNT, SlackAnswers, health, raw_write, token_store_learns, writer_on_socket
from tests.test_deployment_mode import deployed

pytestmark = pytest.mark.usefixtures("factory_scene")

PRODUCT = "example-group/example-product"
SHORT = "example-product"
NOTE = "projects/example-group%2Fexample-product/merge_requests/7/notes"
SLACK_TOKEN = "slack-log-canary"
GCLOUD_REFUSED = "gcloud exited 1"
LANDED_URL = f"https://gitlab.com/{PRODUCT}/-/merge_requests/7#note_5150"


def _store() -> BotTokenStore:
    return BotTokenStore(fetch=lambda: "product-write-canary", api="https://gitlab.com/api/v4")


@pytest.fixture(autouse=True)
def learning_forge():
    with token_store_learns():
        yield


def _slack_token() -> str:
    return SLACK_TOKEN


@pytest.mark.parametrize(
    "env", [{MODE_SETTING: "personal"}, {SLACK_OWNER_DM_ONLY_SETTING: "0"}], ids=["personal", "pinned-in-company"]
)
def test_under_the_slack_pin_the_writer_posts_its_line_nowhere_and_the_write_still_lands(env: dict[str, str]) -> None:
    with deployed(env), writer_on_socket(tokens=_store(), slack_fetch=_slack_token) as (path, seen, _answers):
        ForgeWriterRelay(path).send("POST", NOTE, {"body": "x"})

    assert (seen.slack.requests, len(seen.recorded)) == ([], 1)


def test_the_writer_posts_to_the_channel_its_own_environment_names(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(LOG_CHANNEL_SETTING, "C0WRITERLOG")
    with writer_on_socket(tokens=_store(), slack_fetch=_slack_token) as (path, seen, _answers):
        ForgeWriterRelay(path).send("POST", NOTE, {"body": "x"})

    (request,) = seen.slack.requests
    assert json.loads(request.content)["channel"] == "C0WRITERLOG"


def test_with_no_channel_in_its_environment_the_writer_posts_no_line(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(LOG_CHANNEL_SETTING, raising=False)
    with writer_on_socket(tokens=_store(), slack_fetch=_slack_token) as (path, seen, _answers):
        ForgeWriterRelay(path).send("POST", NOTE, {"body": "x"})

    assert (seen.slack.requests, len(seen.recorded)) == ([], 1)


class TestOneLinePerWrite:
    def test_a_landed_write_posts_its_link_and_run_to_the_pinned_channel_as_the_factory_bot(self) -> None:
        with writer_on_socket(tokens=_store(), slack_fetch=_slack_token) as (path, seen, _answers):
            ForgeWriterRelay(path).send("POST", NOTE, {"body": "x"})

        (request,) = seen.slack.requests
        assert request.headers["authorization"] == f"Bearer {SLACK_TOKEN}"
        assert json.loads(request.content)["channel"] == WRITE_LOG_CHANNEL_ID
        assert seen.slack.texts == [
            f"note {SHORT} · <{LANDED_URL}|{SHORT}!7> · run {seen.recorded[0].run_id} · {BOT_ACCOUNT}"
        ]

    def test_an_over_cap_write_posts_a_refused_line_and_the_next_one_posts_nothing_twice(self) -> None:
        with writer_on_socket(tokens=_store(), limits=WriteLimits(per_item_per_hour=1), slack_fetch=_slack_token) as (
            path,
            seen,
            _answers,
        ):
            relay = ForgeWriterRelay(path)
            relay.send("POST", NOTE, {"body": "1"})
            with pytest.raises(ForgeWriterRefusedError):
                relay.send("POST", NOTE, {"body": "2"})

        landed, refused = seen.slack.texts
        assert landed.startswith(f"note {SHORT} · ")
        assert refused.startswith(f"refused note {SHORT}: ")
        assert "1 writes in the last hour" in refused

    def test_a_write_gitlab_refuses_posts_no_line(self) -> None:
        with writer_on_socket(tokens=_store(), slack_fetch=_slack_token) as (path, seen, answers):
            answers.statuses = [500]
            ForgeWriterRelay(path).send("POST", NOTE, {"body": "x"})

        assert seen.slack.requests == []

    def test_a_write_whose_answer_never_came_back_posts_a_line_saying_it_may_have_gone_out(self) -> None:
        with writer_on_socket(tokens=_store(), slack_fetch=_slack_token) as (path, seen, answers):
            answers.failure = httpx.ReadTimeout("slow")
            ForgeWriterRelay(path).send("POST", NOTE, {"body": "x"})

        (text,) = seen.slack.texts
        assert text == (
            f"note {SHORT} · no answer came back ({BOT_ACCOUNT}: ReadTimeout), it may have gone out"
            f" · run {seen.recorded[0].run_id}"
        )

    def test_a_write_that_never_connected_posts_no_line(self) -> None:
        with writer_on_socket(tokens=_store(), slack_fetch=_slack_token) as (path, seen, answers):
            answers.failure = httpx.ConnectError("no route")
            ForgeWriterRelay(path).send("POST", NOTE, {"body": "x"})

        assert seen.slack.requests == []

    def test_a_caller_cannot_mention_the_channel_through_the_text_it_controls(self) -> None:
        body = {"method": "POST", "endpoint": "projects/x/merge_requests/1/approve", "run": "<!channel> <@U1>"}
        with writer_on_socket(tokens=_store(), slack_fetch=_slack_token) as (path, seen, _answers):
            raw_write(path, body)

        (text,) = seen.slack.texts
        assert "&lt;!channel&gt; &lt;@U1&gt;" in text
        assert "<" not in text


class TestSlackNeverGetsInTheWay:
    @pytest.mark.parametrize(
        "failure",
        [500, {"ok": False, "error": "channel_not_found"}, httpx.ReadTimeout("slow"), RuntimeError("a bug")],
        ids=["server error", "slack says no", "timeout", "unexpected bug"],
    )
    def test_a_failed_post_leaves_the_write_landed_and_the_next_write_posts_each_line_once(
        self, failure: object
    ) -> None:
        with writer_on_socket(tokens=_store(), slack_fetch=_slack_token) as (path, seen, answers):
            seen.slack.replies = [failure, {"ok": True, "ts": "1.2"}]
            relay = ForgeWriterRelay(path)
            statuses = []
            for note_id in (11, 12, 13):
                answers.body = {"id": note_id}
                statuses.append(relay.send("POST", NOTE, {"body": str(note_id)}).status_code)

        assert statuses == [201, 201, 201]
        assert [entry.status for entry in seen.recorded] == ["landed"] * 3
        failed_attempt, *posted = seen.slack.texts
        assert [line.split("#note_")[1].split("|")[0] for line in posted] == ["11", "12", "13"]
        assert posted[0] == failed_attempt

    def test_a_dead_slack_token_is_fetched_again_for_the_next_post(self) -> None:
        fetched: list[str] = []

        def fetch() -> str:
            fetched.append("asked")
            return SLACK_TOKEN

        with writer_on_socket(tokens=_store(), slack_fetch=fetch) as (path, seen, _answers):
            seen.slack.replies = [{"ok": False, "error": "invalid_auth"}, {"ok": True, "ts": "1.2"}]
            relay = ForgeWriterRelay(path)
            relay.send("POST", NOTE, {"body": "1"})
            relay.send("POST", NOTE, {"body": "2"})

        assert len(fetched) == 2

    def test_an_unreadable_secret_stops_no_write_and_its_lines_post_once_the_secret_reads(self) -> None:
        now = [0.0]
        outcomes: list[str | Exception] = [SecretUnreadableError(GCLOUD_REFUSED), SLACK_TOKEN]

        def fetch() -> str:
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        with writer_on_socket(tokens=_store(), slack_fetch=fetch, slack_clock=lambda: now[0]) as (path, seen, _a):
            relay = ForgeWriterRelay(path)
            first = relay.send("POST", NOTE, {"body": "1"})
            unreadable = health(path).json()["log"]
            relay.send("POST", NOTE, {"body": "2"})
            now[0] = 10_000.0
            relay.send("POST", NOTE, {"body": "3"})
            readable = health(path).json()["log"]

        assert first.status_code == 201
        assert GCLOUD_REFUSED in unreadable
        assert readable == ""
        assert len(seen.slack.texts) == 3

    def test_a_secret_that_cannot_be_read_is_not_asked_for_again_on_every_write(self) -> None:
        asked: list[int] = []

        def fetch() -> str:
            asked.append(1)
            raise SecretUnreadableError(GCLOUD_REFUSED)

        with writer_on_socket(tokens=_store(), slack_fetch=fetch) as (path, seen, _answers):
            relay = ForgeWriterRelay(path)
            for n in range(3):
                relay.send("POST", NOTE, {"body": str(n)})

        assert len(asked) == 1
        assert seen.slack.requests == []


class TestTheLedgerKeepsWhatIsOwed:
    def test_a_line_is_claimed_by_one_poster_and_released_when_it_is_not_posted(self, tmp_path: Path) -> None:
        ledger = Ledger(tmp_path / "ledger.db")
        ledger.refuse(project=PRODUCT, item="merge_requests/7", kind="note", caller=Caller("r"), reason="no")
        (entry,) = ledger.unlogged(10)

        assert ledger.claim_log(entry.id) is True
        assert ledger.claim_log(entry.id) is False
        assert ledger.unlogged(10) == []

        ledger.release_log(entry.id)
        assert ledger.unlogged(10) == [entry]

    def test_a_write_still_in_flight_is_not_owed_a_line_yet(self, tmp_path: Path) -> None:
        ledger = Ledger(tmp_path / "ledger.db")
        ledger.reserve(project=PRODUCT, item="merge_requests/7", kind="note", caller=Caller("r"), limits=WriteLimits())

        assert ledger.unlogged(10) == []

    def test_a_write_that_never_closed_out_is_announced_once_as_unconfirmed(self, tmp_path: Path) -> None:
        now = [1_000_000.0]
        ledger = Ledger(tmp_path / "ledger.db", clock=lambda: now[0])
        ledger.reserve(
            project=PRODUCT, item="merge_requests/7", kind="note", caller=Caller("crashed"), limits=WriteLimits()
        )
        slack = SlackAnswers()

        with patch("teatree.forge_writer.slack_log.httpx.post", slack.post):
            log = SlackLog(ledger, fetch=_slack_token)
            now[0] += 60.0
            log.announce()
            assert slack.texts == []
            now[0] += 61.0
            log.announce()
            log.announce()

        assert slack.texts == [f"note {SHORT} · no outcome was recorded, it may have gone out · run crashed"]

    def test_only_the_oldest_lines_are_posted_per_write(self, tmp_path: Path) -> None:
        ledger = Ledger(tmp_path / "ledger.db")
        for n in range(15):
            ledger.refuse(project=PRODUCT, item="merge_requests/7", kind="note", caller=Caller(str(n)), reason="no")
        slack = SlackAnswers()

        with patch("teatree.forge_writer.slack_log.httpx.post", slack.post):
            SlackLog(ledger, fetch=_slack_token).announce()

        assert [text.rsplit(" ", 1)[1] for text in slack.texts] == [str(n) for n in range(10)]


class TestWhatRunsAfterTheWriteHasLandedIsBounded:
    def test_a_slow_slack_ends_the_drain_at_its_time_budget_and_leaves_the_rest_owed(self, tmp_path: Path) -> None:
        ledger = Ledger(tmp_path / "ledger.db")
        for n in range(10):
            ledger.refuse(project=PRODUCT, item="merge_requests/7", kind="note", caller=Caller(str(n)), reason="no")
        now = [0.0]
        slack = SlackAnswers()

        def four_seconds_per_post(url: str, **kwargs: object) -> httpx.Response:
            now[0] += 4.0
            return slack.post(url, **kwargs)

        with patch("teatree.forge_writer.slack_log.httpx.post", four_seconds_per_post):
            SlackLog(ledger, fetch=_slack_token, clock=lambda: now[0]).announce()

        assert len(slack.texts) == 2
        assert len(ledger.unlogged(20)) == 8

    def test_the_slack_secret_is_read_on_a_timeout_far_under_the_callers_wait(self) -> None:
        done = SimpleNamespace(returncode=0, stdout=SLACK_TOKEN)

        with patch("teatree.forge_writer.secret_fetch.run_bounded_group", return_value=done) as run:
            assert fetch_slack_token() == SLACK_TOKEN

        assert run.call_args.kwargs["timeout"] <= 10.0


class TestALineCarryingACredentialNeverReachesSlack:
    def test_a_token_in_the_reason_is_posted_scrubbed(self, tmp_path: Path) -> None:
        token = "glpat-" + "Kq3" * 8
        ledger = Ledger(tmp_path / "ledger.db")
        ledger.refuse(project=PRODUCT, item="merge_requests/7", kind="note", caller=Caller("r"), reason=f"bad {token}")
        slack = SlackAnswers()

        with patch("teatree.forge_writer.slack_log.httpx.post", slack.post):
            SlackLog(ledger, fetch=_slack_token).announce()

        (text,) = slack.texts
        assert token not in text
        assert ledger.unlogged(10) == []

    def test_a_line_the_check_still_refuses_is_closed_out_and_never_queued_again(self, tmp_path: Path) -> None:
        key_block = "-----BEGIN " + "PRIVATE KEY-----"
        ledger = Ledger(tmp_path / "ledger.db")
        ledger.refuse(project=PRODUCT, item="merge_requests/7", kind="note", caller=Caller("r"), reason=key_block)
        slack = SlackAnswers()
        log = SlackLog(ledger, fetch=_slack_token)

        with patch("teatree.forge_writer.slack_log.httpx.post", slack.post):
            log.announce()
            log.announce()

        assert slack.requests == []
        assert ledger.unlogged(10) == []
        assert "a private key block" in log.problem
