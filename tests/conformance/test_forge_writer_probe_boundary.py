"""The rows the writer probe asks, in the order a reader wants them; none of them changes anything."""

from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.box_probe.box_probe_rows import Row, State
from teatree.forge_writer.probe import boundary
from teatree.seam_default import overlay_settings
from tests._factory_store_fakes import fake_venue
from tests._memory_secret_store import store_holding

_ROW_FUNCTIONS = ("metadata_row", "secret_manager_row")
_WRITER_RULES = [
    "forge-writer:ci-files-readable",
    "forge-writer:ci-files-covered",
    "forge-writer:ci-config-path",
    "forge-writer:ruled-project-ids",
]
_HEALTH = {"projects": ["a/b"], "account": "factory-bot"}
_BOT = "bot-token"


def _named(name: str) -> Row:
    return Row(name, State.OK, "")


@pytest.fixture
def venue_with_a_writer():
    patches = [
        patch.dict("os.environ", {"FACTORY_FORGE_WRITER_SOCKET": "/run/factory-forge-writer/writer.sock"}),
        patch.object(boundary, "health_row", return_value=(_named("forge-writer"), _HEALTH)),
        *(patch.object(boundary, name, return_value=_named(name)) for name in _ROW_FUNCTIONS),
        patch.object(boundary, "bot_membership_row", return_value=_named("bot_membership_row")),
        patch.object(boundary, "writer_rules_rows", return_value=[_named(name) for name in _WRITER_RULES]),
        patch.object(boundary, "factory_bot_token", return_value=_BOT),
    ]
    for started in patches:
        started.start()
    yield
    for started in reversed(patches):
        started.stop()


def test_the_probe_asks_the_writer_the_metadata_server_secret_manager_and_the_bot(
    venue_with_a_writer,
) -> None:
    checks = [row.check for row in boundary.forge_writer_rows()]

    assert checks == ["forge-writer", *_ROW_FUNCTIONS, "bot_membership_row", "forge-writer:owner-pool", *_WRITER_RULES]


def test_a_venue_without_a_writer_asks_only_the_one_row() -> None:
    with patch.dict("os.environ", {"FACTORY_FORGE_WRITER_SOCKET": ""}):
        rows = boundary.forge_writer_rows()

    assert [row.check for row in rows] == ["forge-writer"]


class TestTheFactoryBotToken(TestCase):
    def test_it_is_the_bots_own_entry_and_never_the_owners_token(self) -> None:
        held = {
            overlay_settings.GITLAB_FACTORY_BOT_TOKEN_PASS_KEY: "bot-pat",
            overlay_settings.GITLAB_TOKEN_PASS_KEY: "owner-pat",
        }
        with fake_venue(mounted=False), store_holding(held):
            assert boundary.factory_bot_token() == "bot-pat"
