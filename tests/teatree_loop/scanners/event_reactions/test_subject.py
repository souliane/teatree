"""Each reaction reads what an event is about through one reader per forge: the same subject from either forge."""

import pytest

from teatree.core.models import IncomingEvent
from teatree.loop.scanners.event_reactions.subject import (
    BranchRun,
    IssueText,
    RequestSubject,
    branch_run,
    issue_text,
    request_subject,
)
from teatree.types import RawAPIDict
from tests import _github_deliveries as github
from tests.teatree_loop.scanners.event_reactions._merge_request_events import (
    IID,
    MR_URL,
    PROJECT,
    merge_request_webhook,
    pipeline_webhook,
)

_GITLAB_HEAD = "a" * 40
_PULL_URL = f"https://github.com/{github.REPO}/pull/7"


def _event(source: str, event_name: str, payload: RawAPIDict) -> IncomingEvent:
    return IncomingEvent(source=source, event_name=event_name, payload_json=payload)


@pytest.mark.parametrize(
    ("event", "subject"),
    [
        (
            _event("gitlab", "merge_request", merge_request_webhook("update")),
            RequestSubject(PROJECT, IID, _GITLAB_HEAD, MR_URL, ""),
        ),
        (
            _event("github", "pull_request", github.pull_request("synchronize")),
            RequestSubject(github.REPO, 7, github.HEAD, _PULL_URL, "Add the example feature"),
        ),
        (
            _event("gitlab", "pipeline", pipeline_webhook("failed")),
            RequestSubject(PROJECT, IID, _GITLAB_HEAD, "", "Show the delivery date"),
        ),
        (
            _event("github", "check_suite", github.check_suite("failure")),
            RequestSubject(github.REPO, 7, github.HEAD, _PULL_URL, ""),
        ),
        (
            _event("github", "pull_request_review", github.review()),
            RequestSubject(github.REPO, 7, github.HEAD, _PULL_URL, "Add the example feature"),
        ),
        (_event("github", "push", github.push()), None),
        (_event("github", "issues", github.issue()), None),
    ],
    ids=["gitlab-request", "github-request", "gitlab-pipeline", "github-suite", "github-review", "push", "issue"],
)
def test_the_request_an_event_is_about_reads_alike_on_both_forges(
    event: IncomingEvent, subject: RequestSubject | None
) -> None:
    assert request_subject(event) == subject


@pytest.mark.parametrize(
    ("event", "run"),
    [
        (
            _event("gitlab", "pipeline", {**pipeline_webhook("success"), "merge_request": None}),
            BranchRun(PROJECT, "feature", _GITLAB_HEAD),
        ),
        (
            _event("github", "check_suite", github.check_suite(pull_numbers=())),
            BranchRun(github.REPO, "example-branch", github.HEAD),
        ),
        (_event("github", "check_suite", github.check_suite()), None),
    ],
    ids=["gitlab-branch-pipeline", "github-branch-suite", "github-suite-naming-a-request"],
)
def test_a_run_that_names_no_request_reads_as_its_branch(event: IncomingEvent, run: BranchRun | None) -> None:
    assert branch_run(event) == run


def test_an_issue_edit_reads_its_address_description_and_change_on_both_forges() -> None:
    gitlab_issue = {
        "object_kind": "issue",
        "object_attributes": {"url": "https://gitlab.com/team/project/-/issues/1", "description": "now"},
        "changes": {"description": {"previous": "before", "current": "now"}},
    }

    assert issue_text(_event("gitlab", "issue", gitlab_issue)) == IssueText(
        "https://gitlab.com/team/project/-/issues/1", "now", {"previous": "before", "current": "now"}
    )
    assert issue_text(_event("github", "issues", github.issue("edited", body="now", previous="before"))) == IssueText(
        f"https://github.com/{github.REPO}/issues/11", "now", {"previous": "before", "current": "now"}
    )


def test_a_github_item_that_names_no_page_has_no_address_and_never_its_api_one() -> None:
    pull, issue = github.pull_request("synchronize"), github.issue("edited", body="now", previous="before")
    for part, kind in ((pull["pull_request"], "pulls/7"), (issue["issue"], "issues/11")):
        del part["html_url"]
        part["url"] = f"https://api.github.com/repos/{github.REPO}/{kind}"

    assert request_subject(_event("github", "pull_request", pull)) == RequestSubject(
        github.REPO, 7, github.HEAD, "", "Add the example feature"
    )
    assert issue_text(_event("github", "issues", issue)) is None
