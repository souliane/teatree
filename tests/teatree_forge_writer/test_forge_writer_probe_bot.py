"""The bot row compares the bot's measured level with the expected one, and no probe row sends a write."""

from unittest.mock import patch

import httpx
from django.test import TestCase

from teatree.box_probe.box_probe_rows import State
from teatree.forge_identity.expected_levels import expected_bot_levels
from teatree.forge_writer.probe import boundary
from teatree.forge_writer.probe.rows import bot_membership_row
from teatree.forge_writer.relay import ForgeWriterRelay
from teatree.ops.models import GitLabProject

BOT = "bot-token"
BOT_ACCOUNT = "factory-bot"
PRODUCT = "example-group/example-product"
LEARNT = "example-group/some-group-project"


def _levels_of_the_table() -> dict[str, int]:
    return dict(expected_bot_levels())


class _Gitlab:
    def __init__(self, levels: dict[str, int], *, failing: dict[str, int] | None = None) -> None:
        self.levels = levels
        self.failing = failing or {}
        self.methods: list[str] = []

    def get(self, url: str, *, headers: dict[str, str], **_: object) -> httpx.Response:
        request = httpx.Request("GET", url)
        assert headers["PRIVATE-TOKEN"] == BOT
        self.methods.append(request.method)
        if url.endswith("/user"):
            return httpx.Response(200, json={"id": 71, "username": BOT_ACCOUNT}, request=request)
        path = url.split("/projects/", 1)[1].split("/members", 1)[0].replace("%2F", "/")
        if path in self.failing:
            return httpx.Response(self.failing[path], json={}, request=request)
        level = self.levels.get(path, 0)
        if level == 0:
            return httpx.Response(404, json={"message": "404 Not Found"}, request=request)
        return httpx.Response(200, json={"id": 1, "access_level": level}, request=request)


class _Relay:
    def __init__(self, health: dict[str, object]) -> None:
        self.reported = health

    def health(self) -> dict[str, object]:
        return self.reported

    def send(self, *_args: object, **_kwargs: object) -> None:
        msg = "a probe row posted through the writer"
        raise AssertionError(msg)


class TestTheBotRowComparesTheMeasuredLevelWithTheExpectedOne(TestCase):
    def setUp(self) -> None:
        GitLabProject.objects.learn(1, LEARNT)

    def row(self, gitlab: _Gitlab, health: dict[str, object] | None = None):
        with patch("teatree.forge_client.pool.api.get", gitlab.get):
            return bot_membership_row(health, bot_token=BOT)

    def test_the_table_expects_developer_on_the_ruled_and_factory_repositories_and_judges_no_other(self) -> None:
        assert expected_bot_levels()[PRODUCT] == 30
        assert expected_bot_levels()["example-group/tooling/example-factory"] == 30
        assert LEARNT not in expected_bot_levels()

    def test_every_level_equal_to_the_expected_one_is_ok(self) -> None:
        row = self.row(_Gitlab(_levels_of_the_table()))

        assert (row.check, row.state) == ("forge-writer:bot", State.OK)

    def test_a_level_that_differs_is_red_and_names_the_repository_and_both_levels(self) -> None:
        row = self.row(_Gitlab(_levels_of_the_table() | {PRODUCT: 20}))

        assert row.state is State.RED
        assert f"{PRODUCT} (measured 20, expected 30)" in row.detail

    def test_a_project_outside_the_declarations_is_never_read(self) -> None:
        gitlab = _Gitlab(_levels_of_the_table(), failing={LEARNT: 503})
        row = self.row(gitlab, {"account": BOT_ACCOUNT, "projects": [LEARNT]})

        assert row.state is State.OK

    def test_a_level_that_cannot_be_read_is_a_warning_naming_the_repository(self) -> None:
        row = self.row(_Gitlab(_levels_of_the_table(), failing={PRODUCT: 503}))

        assert row.state is State.WARN
        assert PRODUCT in row.detail

    def test_a_writer_that_signs_in_as_the_bot_is_ok_because_the_bot_is_the_writers_credential(self) -> None:
        row = self.row(_Gitlab(_levels_of_the_table()), {"account": BOT_ACCOUNT, "projects": [PRODUCT]})

        assert row.state is State.OK

    def test_the_comparison_of_the_account_ignores_case(self) -> None:
        row = self.row(_Gitlab(_levels_of_the_table()), {"account": BOT_ACCOUNT.upper()})

        assert row.state is State.OK

    def test_a_writer_that_signs_in_as_another_account_is_a_warning_naming_both(self) -> None:
        row = self.row(_Gitlab(_levels_of_the_table()), {"account": "someone-else"})

        assert row.state is State.WARN
        assert f"someone-else, not as the factory bot {BOT_ACCOUNT}" in row.detail

    def test_a_writer_that_does_not_report_its_account_is_a_warning(self) -> None:
        row = self.row(_Gitlab(_levels_of_the_table()), {"projects": [PRODUCT]})

        assert row.state is State.WARN
        assert "does not report the account" in row.detail

    def test_a_writer_that_reports_an_empty_account_because_its_token_is_unreadable_is_a_warning(self) -> None:
        row = self.row(_Gitlab(_levels_of_the_table()), {"account": "", "readable": False})

        assert row.state is State.WARN
        assert "does not report the account" in row.detail

    def test_a_level_that_differs_stays_red_whatever_account_the_writer_reports(self) -> None:
        row = self.row(_Gitlab(_levels_of_the_table() | {PRODUCT: 20}), {"account": BOT_ACCOUNT})

        assert row.state is State.RED


class TestNoProbeRowSendsAWrite(TestCase):
    def test_the_rows_a_probe_run_asks_make_only_get_requests_and_never_send_through_the_writer(self) -> None:
        gitlab = _Gitlab(_levels_of_the_table())
        relay = _Relay({"readable": True, "projects": [PRODUCT], "account": BOT_ACCOUNT})
        with (
            patch("teatree.forge_client.pool.api.get", gitlab.get),
            patch.object(boundary, "factory_bot_token", return_value=BOT),
            patch.object(boundary, "metadata_row"),
            patch.object(boundary, "secret_manager_row"),
            patch.object(ForgeWriterRelay, "for_venue", return_value=relay),
        ):
            rows = boundary.forge_writer_rows()

        assert "forge-writer:bot" in {row.check for row in rows}
        assert set(gitlab.methods) == {"GET"}
