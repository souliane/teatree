import pytest

from teatree.agents.review_nit_policy import normalize_review_envelope


def test_nit_only_hold_becomes_merge_safe() -> None:
    envelope = {"verdict": "hold", "findings": [{"severity": "minor", "kind": "nit", "summary": "name"}]}

    normalized = normalize_review_envelope(envelope)

    assert normalized["verdict"] == "merge_safe"
    assert normalized["findings"][0]["kind"] == "nit"


def test_blocking_finding_overrides_merge_safe() -> None:
    envelope = {
        "verdict": "merge_safe",
        "findings": [{"severity": "major", "summary": "wrong result", "reproduction": "pytest result: failed"}],
    }

    assert normalize_review_envelope(envelope)["verdict"] == "hold"


def test_explicit_note_does_not_turn_merge_safe_into_hold() -> None:
    envelope = {
        "verdict": "merge_safe",
        "findings": [{"severity": "low", "kind": "note", "basis": "executed", "summary": "context"}],
    }

    normalized = normalize_review_envelope(envelope)

    assert normalized["verdict"] == "merge_safe"
    assert normalized["findings"][0]["kind"] == "note"


def test_a_red_check_keeps_a_nit_only_hold() -> None:
    envelope = {
        "verdict": "hold",
        "gh_verify_result": "failed",
        "findings": [{"severity": "minor", "kind": "nit", "summary": "name"}],
    }

    assert normalize_review_envelope(envelope)["verdict"] == "hold"


def test_a_finding_keeps_the_failure_scenario_its_reviewer_gave_it() -> None:
    envelope = {
        "verdict": "hold",
        "findings": [
            {"severity": "major", "summary": "no MR yet", "failure_scenario": "it is dropped"},
            {"severity": "major", "summary": "the lock is taken twice", "failure_scenario": "  a retry deadlocks  "},
            {"severity": "major", "summary": "the lock is released early"},
        ],
    }

    findings = normalize_review_envelope(envelope, opened=False)["findings"]

    assert [(f["summary"], f.get("failure_scenario")) for f in findings] == [
        ("the lock is taken twice", "  a retry deadlocks  "),
        ("the lock is released early", None),
    ]


_TEXT_SUBJECTS = ("mr_description", "commit_message")


_FORGE_READ = "glab api projects/10001/merge_requests/90/closes_issues -> []"


def _executed_finding(subject: str, *, severity: str = "high", **fields: object) -> dict[str, object]:
    return {
        "severity": severity,
        "kind": "blocking",
        "basis": "executed",
        "subject": subject,
        "summary": "no closing keyword",
        "reproduction": _FORGE_READ,
        **fields,
    }


@pytest.mark.parametrize("subject", _TEXT_SUBJECTS)
def test_an_executed_text_finding_is_forced_to_a_nit_and_the_hold_becomes_merge_safe(subject: str) -> None:
    envelope = {"verdict": "hold", "findings": [_executed_finding(subject)]}

    normalized = normalize_review_envelope(envelope)

    assert normalized["verdict"] == "merge_safe"
    assert (normalized["findings"][0]["kind"], normalized["findings"][0]["severity"]) == ("nit", "nit")
    assert normalized["findings"][0]["subject"] == subject


@pytest.mark.parametrize("subject", _TEXT_SUBJECTS)
def test_a_merge_safe_with_a_text_finding_is_not_turned_into_a_hold(subject: str) -> None:
    envelope = {"verdict": "merge_safe", "findings": [_executed_finding(subject, severity="major")]}

    assert normalize_review_envelope(envelope)["verdict"] == "merge_safe"


def test_a_text_finding_beside_a_code_blocker_keeps_the_hold_and_the_blocker() -> None:
    code = {"severity": "major", "kind": "blocking", "summary": "wrong result", "reproduction": "pytest: failed"}
    envelope = {"verdict": "hold", "findings": [_executed_finding("commit_message"), code]}

    normalized = normalize_review_envelope(envelope)

    assert normalized["verdict"] == "hold"
    assert [finding["kind"] for finding in normalized["findings"]] == ["nit", "blocking"]


def test_a_text_finding_beside_a_note_still_flips_the_hold() -> None:
    note = {"severity": "low", "kind": "note", "basis": "venue_limit", "summary": "cannot run the suite here"}
    envelope = {"verdict": "hold", "findings": [_executed_finding("mr_description"), note]}

    normalized = normalize_review_envelope(envelope)

    assert normalized["verdict"] == "merge_safe"
    assert [finding["kind"] for finding in normalized["findings"]] == ["nit", "note"]


def test_a_red_check_keeps_a_hold_whose_only_blocker_was_a_text_finding() -> None:
    envelope = {"verdict": "hold", "gh_verify_result": "failed", "findings": [_executed_finding("mr_description")]}

    assert normalize_review_envelope(envelope)["verdict"] == "hold"


@pytest.mark.parametrize("subject", _TEXT_SUBJECTS)
@pytest.mark.parametrize(
    "fields",
    [
        {"file": "src/a.py", "line": 7, "reproduction": "pytest tests/test_a.py -> 1 failed"},
        {"file": "src/a.py"},
        {"reproduction": "Regex over the MR description returned False."},
        {"reproduction": "pytest tests/test_a.py -> 1 failed"},
        {"reproduction": "make test -> failed"},
        {"reproduction": f"{_FORGE_READ}; make test -> failed"},
    ],
    ids=["located-with-test", "file-only", "prose", "pytest", "make", "forge-read-then-build"],
)
def test_a_text_finding_is_a_nit_that_never_holds_however_it_was_proved(
    subject: str, fields: dict[str, object]
) -> None:
    envelope = {"verdict": "hold", "findings": [_executed_finding(subject, **fields)]}

    normalized = normalize_review_envelope(envelope)

    assert normalized["verdict"] == "merge_safe"
    assert normalized["findings"][0]["kind"] == "nit"
    assert normalized["findings"][0]["severity"] == "nit"


def test_a_text_finding_with_no_reproduction_is_a_nit() -> None:
    bare = {key: value for key, value in _executed_finding("mr_description").items() if key != "reproduction"}
    envelope = {"verdict": "hold", "findings": [bare]}

    normalized = normalize_review_envelope(envelope)

    assert normalized["verdict"] == "merge_safe"
    assert normalized["findings"][0]["kind"] == "nit"


def test_a_commit_message_finding_read_with_git_log_is_a_nit() -> None:
    finding = _executed_finding("commit_message", reproduction="git log --format=%B abc1234..def5678 -> no keyword")

    normalized = normalize_review_envelope({"verdict": "hold", "findings": [finding]})

    assert normalized["verdict"] == "merge_safe"
    assert normalized["findings"][0]["kind"] == "nit"


def test_a_finding_with_no_subject_is_still_read_as_code() -> None:
    legacy = {key: value for key, value in _executed_finding("mr_description").items() if key != "subject"}
    envelope = {"verdict": "hold", "findings": [legacy]}

    normalized = normalize_review_envelope(envelope)

    assert normalized["verdict"] == "hold"
    assert normalized["findings"][0]["kind"] == "blocking"


@pytest.mark.parametrize(
    ("necessity", "scope", "kind"),
    [("optional", "in_change", "nit"), ("required", "outside_change", "note"), ("optional", "outside_change", "note")],
)
def test_a_reproduced_blocker_the_change_does_not_need_or_carry_never_holds(
    necessity: str, scope: str, kind: str
) -> None:
    finding = {"severity": "major", "summary": "off by one", "basis": "executed", "reproduction": "pytest: 1 failed"}
    envelope = {"verdict": "hold", "findings": [{**finding, "necessity": necessity, "scope": scope}]}

    normalized = normalize_review_envelope(envelope)

    assert (normalized["verdict"], normalized["findings"][0]["kind"]) == ("merge_safe", kind)


@pytest.mark.parametrize(
    ("severity", "answers"),
    [
        ("major", {}),
        ("major", {"necessity": "required", "scope": "in_change"}),
        ("major", {"scope": "somewhere"}),
        ("critical", {"necessity": "optional", "scope": "outside_change"}),
    ],
)
def test_a_reproduced_blocker_the_change_needs_and_carries_or_that_does_not_say_or_is_critical_still_holds(
    severity: str, answers: dict[str, str]
) -> None:
    finding = {"severity": severity, "summary": "off by one", "basis": "executed", "reproduction": "pytest: 1 failed"}

    normalized = normalize_review_envelope({"verdict": "hold", "findings": [{**finding, **answers}]})

    assert (normalized["verdict"], normalized["findings"][0]["kind"]) == ("hold", "blocking")
