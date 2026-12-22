import pytest

from teatree.core.models.finding_standard import Finding, FindingKind, normalize_finding_kind


def test_a_blocking_severity_overrides_a_nit_label() -> None:
    assert normalize_finding_kind("nit", "major") == FindingKind.BLOCKING
    assert normalize_finding_kind("blocking", "nit") == FindingKind.BLOCKING


def test_unknown_or_missing_kind_fails_closed() -> None:
    assert normalize_finding_kind("unknown", "nit") == FindingKind.BLOCKING
    assert normalize_finding_kind("", "nit") == FindingKind.BLOCKING
    assert normalize_finding_kind("", "minor") == FindingKind.BLOCKING
    assert normalize_finding_kind("nit", "minor") == FindingKind.NIT


def test_explicit_note_cannot_hide_a_reproduced_blocker() -> None:
    finding = Finding(
        severity="blocker", kind="note", basis="executed", reproduction="pytest fails: 1 failed", summary="failure"
    )
    assert finding.kind == FindingKind.BLOCKING


@pytest.mark.parametrize("basis", ["documentation", "venue_limit"])
def test_a_documentation_or_venue_finding_that_carries_a_reproduction_stays_blocking(basis: str) -> None:
    finding = Finding(
        severity="major", kind="blocking", basis=basis, reproduction="pytest a.py: 1 failed", summary="failure"
    )

    assert finding.kind == FindingKind.BLOCKING
    assert finding.severity == "major"


def test_a_commit_message_subject_survives_the_stored_round_trip() -> None:
    finding = Finding(severity="nit", kind="nit", summary="no closing keyword", subject="commit_message")

    assert finding.as_dict()["subject"] == "commit_message"
    assert Finding.from_dict(finding.as_dict()) == finding


def test_a_commit_message_finding_is_about_the_description_or_commit_message() -> None:
    assert Finding(severity="major", summary="s", subject="commit_message").is_about_description_or_commit_message()


def test_a_code_or_unknown_subject_is_not_about_the_description_or_a_commit_message() -> None:
    for subject in ("", "code", "title"):
        assert not Finding(severity="major", summary="s", subject=subject).is_about_description_or_commit_message()
