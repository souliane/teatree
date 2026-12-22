"""Both forges' issue payloads read the same through the one home, so a GitHub issue is never dropped as unassigned."""

import datetime as dt

import pytest

from teatree.core.intake.factory_admission import (
    IntakeVerdict,
    SuppliedFacts,
    assigned_alone_to,
    assignee_handles,
    decide_issue_intake,
)
from teatree.core.intake.forge_payload import author_of, body_of, created_at_of, login_of, web_page_of, web_url_of
from teatree.core.intake.label_admission import payload_labels
from teatree.types import RawAPIDict

FACTORY = "factory-bot"
FILER = "issue-filer"
BODY = "The export drops the last row.\n\n## Acceptance\n\n- the last row is exported"
EPIC_BODY = "## Members\n\n- [x] #3848\n- [x] #3892\n- [x] #4035\n"
FILED = dt.datetime(2026, 8, 1, 9, tzinfo=dt.UTC)

GITLAB_ISSUE: RawAPIDict = {
    "id": 9101,
    "iid": 41,
    "web_url": "https://gitlab.com/acme/widget/-/issues/41",
    "title": "Export drops the last row",
    "description": BODY,
    "state": "opened",
    "author": {"id": 501, "username": FILER},
    "assignee": {"id": 502, "username": FACTORY},
    "assignees": [{"id": 502, "username": FACTORY}],
    "labels": ["bug"],
    "created_at": "2026-08-01T11:00:00.000+02:00",
}
GITHUB_ISSUE: RawAPIDict = {
    "id": 7101,
    "number": 41,
    "url": "https://api.github.com/repos/acme/widget/issues/41",
    "html_url": "https://github.com/acme/widget/issues/41",
    "title": "Export drops the last row",
    "body": BODY,
    "state": "open",
    "user": {"id": 601, "login": FILER, "type": "User"},
    "assignee": {"id": 602, "login": FACTORY, "type": "Bot"},
    "assignees": [{"id": 602, "login": FACTORY, "type": "Bot"}],
    "labels": [{"id": 31, "name": "bug", "color": "d73a4a"}],
    "created_at": "2026-08-01T09:00:00Z",
}
BOTH_FORGES = pytest.mark.parametrize("issue", [GITLAB_ISSUE, GITHUB_ISSUE], ids=["gitlab", "github"])


@BOTH_FORGES
def test_the_home_reads_the_same_facts_off_both_forges(issue: RawAPIDict) -> None:
    facts = (author_of(issue), body_of(issue), created_at_of(issue), payload_labels(issue), assignee_handles(issue))

    assert facts == (FILER, BODY, FILED, frozenset({"bug"}), [FACTORY])
    assert web_url_of(issue).endswith("/issues/41")
    assert "api." not in web_url_of(issue)


@BOTH_FORGES
def test_an_issue_assigned_to_the_factory_alone_is_acted_on(issue: RawAPIDict) -> None:
    alone = assigned_alone_to(issue, {FACTORY})

    verdict = decide_issue_intake(issue, supplied=SuppliedFacts(work_exists=False, assigned_to_factory=alone))

    assert verdict is IntakeVerdict.ACT_ASSIGNED


@BOTH_FORGES
def test_an_umbrella_body_is_declined_on_both_forges(issue: RawAPIDict) -> None:
    body_key = "description" if "description" in issue else "body"
    umbrella = {**issue, body_key: EPIC_BODY}

    verdict = decide_issue_intake(umbrella, supplied=SuppliedFacts(work_exists=False, assigned_to_factory=True))

    assert verdict is IntakeVerdict.IGNORE_UMBRELLA


def test_an_unreadable_field_degrades_to_empty_never_to_a_wildcard() -> None:
    assert (web_url_of({}), author_of({"user": "not-a-dict"}), login_of({"login": 7}), body_of({"body": None})) == (
        "",
        "",
        "",
        "",
    )
    assert created_at_of({"created_at": "2026-08-01T09:00:00"}) == FILED
    assert created_at_of({"created_at": "not a date"}) is None
    assert created_at_of({"created_at": 1234}) is None


def test_the_page_reader_takes_each_forges_page_and_never_an_api_address() -> None:
    api_only = {key: value for key, value in GITHUB_ISSUE.items() if key != "html_url"}

    assert (web_page_of(GITLAB_ISSUE), web_page_of(GITHUB_ISSUE)) == (GITLAB_ISSUE["web_url"], GITHUB_ISSUE["html_url"])
    assert web_page_of(api_only) == ""
