"""What an admin's recorded order never covers: production writes and personal data in written records."""

import pytest

from teatree.core.answering.standing_order import DANGER_STOPS
from teatree.core.modelkit.hold_the_line import HOLD_THE_LINE_TEXT
from teatree.core.models.owner_grant import ORDER_NEVER_COVERS

_STILL_COVERED = (
    "a credential or a secret",
    "a failing test or CI job",
    "a force push or history rewrite of a default branch",
    "switching off a safety gate",
    "deleting work that exists on no remote",
)
_PRODUCTION_SYSTEM = "a write to or a deletion on a production system"
_WRITTEN_RECORDS = "personal data put into a repository, ticket, merge request, report, log or message"


@pytest.mark.parametrize("wording", [ORDER_NEVER_COVERS, DANGER_STOPS], ids=["the constant", "the danger stops"])
def test_an_order_never_covers_a_production_write_or_deletion(wording: str) -> None:
    assert _PRODUCTION_SYSTEM in wording


@pytest.mark.parametrize("wording", [ORDER_NEVER_COVERS, DANGER_STOPS], ids=["the constant", "the danger stops"])
def test_personal_data_is_excluded_from_every_written_record(wording: str) -> None:
    assert _WRITTEN_RECORDS in wording


@pytest.mark.parametrize("wording", [ORDER_NEVER_COVERS, DANGER_STOPS], ids=["the constant", "the danger stops"])
def test_the_order_exclusions_do_not_ban_all_runtime_test_stage_work(wording: str) -> None:
    assert "a write to a live system" not in wording
    assert "personal or customer data put into" not in wording


@pytest.mark.parametrize("wording", [ORDER_NEVER_COVERS, DANGER_STOPS], ids=["the constant", "the danger stops"])
def test_credentials_and_secrets_are_excluded_without_a_stage_qualification(wording: str) -> None:
    assert ", a credential or a secret, " in wording


def test_an_order_still_never_covers_what_it_never_covered() -> None:
    assert [stop for stop in _STILL_COVERED if stop not in ORDER_NEVER_COVERS] == []


def test_the_hold_the_line_text_names_personal_or_customer_data_and_backups_or_live_data() -> None:
    assert "personal or customer data" in HOLD_THE_LINE_TEXT
    assert "backups or live data" in HOLD_THE_LINE_TEXT
