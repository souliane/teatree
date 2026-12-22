"""A hit is shown only when its needle is still there after the secrets and personal data are masked."""

from collections.abc import Iterator
from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from teatree.core.factory.log_redaction import shown
from teatree.core.factory.log_sources import HIT_CHARS, LOOKAHEAD_CHARS, LogHit, LogQuery
from teatree.core.gates import privacy_gate
from teatree.core.gates.privacy_gate import LEAK_MASK
from tests._planted_leaks import PLANTED_LEAKS, REDACT_TERM, PlantedLeak

AT = datetime(2026, 11, 27, 6, 30, tzinfo=UTC)


def query(needle: str) -> LogQuery:
    return LogQuery(needle, AT, AT, 10)


@pytest.fixture(autouse=True)
def _redact_term() -> Iterator[None]:
    with patch.object(privacy_gate, "overlay_privacy_rules", return_value=([REDACT_TERM], [])):
        yield


@pytest.mark.parametrize("leak", PLANTED_LEAKS, ids=lambda leak: leak.label)
def test_a_fragment_found_only_inside_a_secret_is_not_shown(leak: PlantedLeak) -> None:
    hit = LogHit(AT, "saved_logs", "a.b", leak.line)

    assert shown(query(leak.secret[2:9]), hit) is None


def test_a_needle_beside_a_secret_is_shown_with_the_secret_masked_in_both_fields() -> None:
    secret = PLANTED_LEAKS[0].secret

    hit = shown(query("CLONE"), LogHit(AT, "saved_logs", f"worker {secret}", f"clone with {secret}"))

    assert hit is not None
    assert (hit.at, hit.source) == (AT, "saved_logs")
    assert secret not in f"{hit.where} {hit.text}"


def test_a_long_text_is_cut_to_the_hit_length_after_it_is_masked() -> None:
    hit = shown(query(""), LogHit(AT, "saved_logs", "a.b", "ab " * HIT_CHARS))

    assert hit is not None
    assert len(hit.text) == HIT_CHARS


def test_a_needle_found_only_past_the_cut_returns_no_hit() -> None:
    assert shown(query("needle"), LogHit(AT, "saved_logs", "a.b", "ab " * HIT_CHARS + "needle")) is None


def test_a_window_cut_inside_a_secret_never_shows_the_unmasked_head_of_it() -> None:
    email = next(leak.secret for leak in PLANTED_LEAKS if leak.label == "email")
    head_in_window = len("maria.keller")
    padding = (HIT_CHARS + LOOKAHEAD_CHARS - head_in_window) % (len(email) + 1)
    text = "x" * (padding - 1) + " " + (email + " ") * 200

    hit = shown(query(""), LogHit(AT, "saved_logs", "a.b", text))

    assert hit is not None
    assert LEAK_MASK in hit.text
    assert email[:6] not in hit.text
