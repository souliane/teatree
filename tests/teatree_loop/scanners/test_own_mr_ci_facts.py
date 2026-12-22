"""What the fix brief learns about a red head's pipeline, and what it admits it could not read."""

from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.backends.gitlab.api import GitLabAPI
from teatree.core.merge.gitlab_pipeline import GitLabChecks
from teatree.core.models.own_mr_status import OwnMrStatus
from teatree.loop.scanners.own_mr_ci_facts import ERROR_LINE_CHARS, GitLabRedPipelineReader, RedPipelineFacts

_URL = "https://gitlab.com/acme/widgets/-/merge_requests/7"
_HEAD = "a" * 40
_BASE = "projects/42"
_MERGE_REQUEST = f"{_BASE}/merge_requests/7"
_JOBS = f"{_BASE}/pipelines/4711/jobs?per_page=100"
_TESTS = f"{_BASE}/pipelines/4711/test_report"
_TARGET = f"{_BASE}/pipelines?ref=main&per_page=1"
_TRACE = f"{_BASE}/jobs/9001/trace"

_OPEN = {"state": "opened", "draft": False}
_FAILED_CHECKS = GitLabChecks("failed", {"id": 4711, "sha": _HEAD, "status": "failed"})
_ANSWERS: dict[str, object] = {
    _MERGE_REQUEST: {**_OPEN, "sha": _HEAD, "target_branch": "main", "head_pipeline": {"id": 4711, "sha": _HEAD}},
    _JOBS: [
        {"id": 9001, "name": "backend-tests", "status": "failed", "allow_failure": False},
        {"id": 9002, "name": "lint-docs", "status": "failed", "allow_failure": True},
        {"id": 9003, "name": "build", "status": "success"},
    ],
    _TESTS: {
        "test_suites": [
            {
                "test_cases": [
                    {"status": "failed", "classname": "tests.widgets", "name": "test_renders"},
                    {"status": "error", "classname": "", "name": "test_boots"},
                    {"status": "success", "classname": "tests.widgets", "name": "test_other"},
                ]
            }
        ]
    },
    _TARGET: [{"id": 4700, "status": "success", "ref": "main"}],
    _TRACE: "collecting\nE   AssertionError: the widget is blank\n\nCleaning up project directory\n",
}


class _Client:
    def __init__(self, **overrides: object) -> None:
        self.answers = {**_ANSWERS, **overrides}

    @staticmethod
    def resolve_project(repo_path: str) -> SimpleNamespace | None:
        return SimpleNamespace(project_id=42, default_branch="main") if repo_path == "acme/widgets" else None

    def get_json(self, path: str) -> object:
        return self._answer(path)

    def get_json_paginated(self, path: str) -> list[dict[str, object]]:
        answer = self._answer(path)
        assert isinstance(answer, list)
        return answer

    def get_text(self, path: str) -> str:
        answer = self._answer(path)
        assert isinstance(answer, str)
        return answer

    def _answer(self, path: str) -> object:
        answer = self.answers[path]
        if isinstance(answer, Exception):
            raise answer
        return answer


def _read(client: _Client | None, *, url: str = _URL, head_sha: str = _HEAD) -> RedPipelineFacts:
    with patch("teatree.loop.scanners.own_mr_ci_facts._gitlab_reads", return_value=client):
        return GitLabRedPipelineReader.read(url=url, head_sha=head_sha)


def test_a_red_head_reads_the_pipeline_its_required_failed_jobs_failed_tests_and_the_target_state() -> None:
    assert _read(_Client()) == RedPipelineFacts(
        pipeline_id="4711",
        failed_jobs=("9001 backend-tests",),
        failed_tests=("tests.widgets::test_renders", "test_boots"),
        target_branch="main",
        target_pipeline="success",
        default_branch="main",
        default_pipeline="success",
        error_line="E AssertionError: the widget is blank",
    )


def test_an_unreadable_job_log_is_named_and_the_rest_is_kept() -> None:
    facts = _read(_Client(**{_TRACE: httpx.ConnectError("down")}))

    assert (facts.error_line, facts.failed_jobs) == ("", ("9001 backend-tests",))
    assert facts.not_read == ("job log unreadable (ConnectError)",)


def test_the_brief_and_the_stored_payload_carry_the_last_error_line() -> None:
    facts = RedPipelineFacts(error_line="E AssertionError: the widget is blank")

    assert RedPipelineFacts.from_payload(facts.as_payload()) == facts
    assert "last error line: E AssertionError: the widget is blank" in facts.brief(head_sha=_HEAD)


def test_each_unreadable_part_is_named_and_the_rest_is_kept() -> None:
    boom = httpx.ConnectError("down")
    facts = _read(_Client(**{_JOBS: boom, _TESTS: {"test_suites": []}, _TARGET: []}))

    assert (facts.pipeline_id, facts.target_branch, facts.failed_jobs, facts.failed_tests) == ("4711", "main", (), ())
    assert facts.not_read == (
        "jobs unreadable (ConnectError)",
        "pipeline 4711 published no test report",
        "main has no pipeline",
    )


def test_a_malformed_job_row_is_named_and_the_report_and_branch_reads_are_kept() -> None:
    jobs = [
        {"id": 9001, "name": "backend-tests", "status": "failed", "allow_failure": False},
        "not a job",
        {"id": 9004},
    ]
    facts = _read(_Client(**{_JOBS: jobs}))

    assert facts.failed_jobs == ("9001 backend-tests",)
    assert facts.failed_tests == ("tests.widgets::test_renders", "test_boots")
    assert (facts.target_pipeline, facts.default_pipeline) == ("success", "success")
    assert facts.not_read == ("jobs unreadable (malformed job row)",)


def test_an_unreadable_test_report_or_target_pipeline_is_named() -> None:
    boom = httpx.ConnectError("down")
    facts = _read(_Client(**{_TESTS: boom, _TARGET: boom}))

    assert facts.not_read == ("test report unreadable (ConnectError)", "main pipeline unreadable (ConnectError)")


def test_a_head_that_moved_since_the_scan_is_named() -> None:
    facts = _read(_Client(), head_sha="e" * 40)

    assert facts.not_read == (f"the head moved to {_HEAD[:12]}",)


def test_a_merge_request_with_no_head_pipeline_is_named_without_further_reads() -> None:
    facts = _read(_Client(**{_MERGE_REQUEST: {**_OPEN, "sha": _HEAD, "target_branch": "main"}}))

    assert facts.pipeline_id == ""
    assert facts.not_read == ("the merge request carries no head pipeline",)
    assert facts.target_pipeline == "success"


def test_an_unreadable_merge_request_reads_nothing_else() -> None:
    assert _read(_Client(**{_MERGE_REQUEST: httpx.ConnectError("down")})).not_read == (
        "merge request unreadable (ConnectError)",
    )


def test_an_unknown_project_is_named() -> None:
    facts = _read(_Client(), url="https://gitlab.com/acme/other/-/merge_requests/7")

    assert facts.not_read == ("project acme/other not found",)


def test_a_forge_that_is_not_gitlab_is_named() -> None:
    assert _read(None, url="https://github.com/acme/widgets/pull/7").not_read == (
        "only GitLab merge requests are read",
    )


def test_a_forge_client_that_cannot_be_built_is_named_not_raised() -> None:
    with patch("teatree.loop.scanners.own_mr_ci_facts._gitlab_reads", side_effect=LookupError("no backend")):
        facts = GitLabRedPipelineReader.read(url=_URL, head_sha=_HEAD)

    assert facts.not_read == ("no forge client (LookupError)",)


def test_the_brief_lists_every_fact_it_has_and_caps_the_failed_tests() -> None:
    facts = RedPipelineFacts(
        pipeline_id="4711",
        failed_jobs=("9001 backend-tests", "9004 e2e"),
        failed_tests=tuple(f"t{n}" for n in range(25)),
        target_branch="main",
        target_pipeline="failed",
        not_read=("jobs unreadable (ConnectError)",),
    )

    brief = facts.brief(head_sha=_HEAD)

    assert brief.startswith(
        f"CI facts at head {_HEAD[:12]}: pipeline 4711; failed required jobs: 9001 backend-tests; 9004 e2e;"
    )
    assert "t19 (+5 more)" in brief
    assert "t20" not in brief
    assert brief.endswith("main latest pipeline: failed; not read: jobs unreadable (ConnectError).")


def test_a_brief_with_no_facts_says_so() -> None:
    assert RedPipelineFacts().brief(head_sha="") == "CI facts at head unknown: not read."
    assert RedPipelineFacts(target_pipeline="success").brief(head_sha="") == (
        "CI facts at head unknown: the target branch latest pipeline: success."
    )


def test_facts_survive_the_signal_payload_and_a_malformed_payload_reads_as_no_facts() -> None:
    facts = RedPipelineFacts(pipeline_id="1", failed_jobs=("2 a",), failed_tests=("t",), target_branch="main")

    assert RedPipelineFacts.from_payload(facts.as_payload()) == facts
    assert RedPipelineFacts.from_payload("not a mapping") == RedPipelineFacts()
    assert RedPipelineFacts.from_payload({"failed_jobs": "not a list"}) == RedPipelineFacts()


def test_the_error_line_masks_credentials_drops_terminal_sequences_and_is_capped() -> None:
    token = "glpat" + "-" + "k" * 20
    trace = f"\x1b[31mERROR\x1b[0m: push to https://ci-bot:hunter2-pass@gitlab.com/x.git as {token} " + "y" * 400
    facts = _read(_Client(**{_TRACE: trace}))

    assert facts.error_line.startswith("ERROR: push to https://ci-bot:<redacted>@gitlab.com/x.git as <redacted>")
    assert len(facts.error_line) <= ERROR_LINE_CHARS


def test_a_partial_test_report_keeps_the_identified_failure_in_the_repair_brief() -> None:
    report = {"error_count": 2, "test_suites": [{"test_cases": [{"status": "error", "name": "test_database"}]}]}
    facts = _read(_Client(**{_TESTS: report}))
    assert facts.failed_tests == ("test_database",)
    assert facts.not_read
    assert "test_database" in facts.brief(head_sha=_HEAD)


def test_a_stacked_merge_request_reads_the_default_branch_as_well_as_its_target() -> None:
    facts = _read(
        _Client(
            **{
                _MERGE_REQUEST: {
                    **_OPEN,
                    "sha": _HEAD,
                    "target_branch": "release",
                    "head_pipeline": {"id": 4711, "sha": _HEAD},
                },
                f"{_BASE}/pipelines?ref=release&per_page=1": [{"ref": "release", "status": "failed"}],
            }
        )
    )
    payload = facts.as_payload()
    assert payload["default_branch"] == "main"
    assert payload["default_pipeline"] == "success"
    assert payload["target_pipeline"] == "failed"


class TestPreviouslyRecordedFailedTests(TestCase):
    def test_an_unreadable_default_branch_keeps_the_failed_tests_observed_at_this_head(self) -> None:
        OwnMrStatus.objects.create(
            pr_url=_URL,
            head_sha=_HEAD,
            last_seen_at=timezone.now(),
            facts={"failed_jobs": [], "failed_tests": ["suite::test_render"]},
        )
        with patch(
            "teatree.loop.scanners.own_mr_ci_facts._gitlab_reads",
            return_value=_Client(**{_TARGET: httpx.ConnectError("offline")}),
        ):
            reason = RedPipelineFacts.merge_hold(url=_URL, head_sha=_HEAD, checks=_FAILED_CHECKS)
        assert "tests.widgets::test_renders" in reason
        assert "unreadable" in reason

    def test_a_recovered_default_branch_is_visible_while_the_same_head_still_fails(self) -> None:
        previous = RedPipelineFacts(
            default_branch="main", default_pipeline="failed", failed_tests=("suite::test_render",)
        )
        OwnMrStatus.objects.create(
            pr_url=_URL, head_sha=_HEAD, last_seen_at=timezone.now(), facts=previous.as_payload()
        )
        reads = _Client()
        reads.answers[_TARGET] = [{"ref": "main", "status": "success"}]
        with patch("teatree.loop.scanners.own_mr_ci_facts._gitlab_reads", return_value=reads):
            hold = RedPipelineFacts.merge_hold(url=_URL, head_sha=_HEAD, checks=_FAILED_CHECKS)
        assert "tests.widgets::test_renders" in hold
        assert "default branch main: success" in hold
        reads.answers[_TARGET] = httpx.ConnectError("offline")
        with patch("teatree.loop.scanners.own_mr_ci_facts._gitlab_reads", return_value=reads):
            unreadable = RedPipelineFacts.merge_hold(url=_URL, head_sha=_HEAD, checks=_FAILED_CHECKS)
        assert "unreadable" in unreadable
        assert "last observed failed" not in unreadable

    def test_a_replacement_pipeline_at_one_head_supplies_its_own_tests(self) -> None:
        previous = RedPipelineFacts(pipeline_id="4710", failed_tests=("obsolete",))
        OwnMrStatus.objects.create(
            pr_url=_URL, head_sha=_HEAD, last_seen_at=timezone.now(), facts=previous.as_payload()
        )
        with patch("teatree.loop.scanners.own_mr_ci_facts._gitlab_reads", return_value=_Client()):
            hold = RedPipelineFacts.merge_hold(url=_URL, head_sha=_HEAD, checks=_FAILED_CHECKS)
        assert "test_renders" in hold
        assert "obsolete" not in hold

    def test_partial_or_unreadable_report_is_named_on_the_hold(self) -> None:
        for report, reason in [
            (httpx.ConnectError("offline"), "ConnectError"),
            (
                {"total_count": 4, "test_suites": [{"test_cases": [{"name": "a_test", "status": "error"}]}]},
                "incomplete",
            ),
        ]:
            with (
                self.subTest(reason=reason),
                patch("teatree.loop.scanners.own_mr_ci_facts._gitlab_reads", return_value=_Client(**{_TESTS: report})),
            ):
                hold = RedPipelineFacts.merge_hold(url=_URL, head_sha=_HEAD, checks=_FAILED_CHECKS)
                assert reason in hold
                if reason == "incomplete":
                    assert "a_test" in hold


def test_a_pipeline_from_another_head_names_no_failures() -> None:
    client = _Client(**{_MERGE_REQUEST: {**_OPEN, "sha": _HEAD, "head_pipeline": {"id": 4711, "sha": "b" * 40}}})
    facts = _read(client)
    assert not facts.failed_tests
    assert not facts.pipeline_id
    assert facts.not_read


def test_malformed_pipeline_list_is_unreadable() -> None:
    facts = _read(_Client(**{_TARGET: {"message": "retry"}}))
    assert not facts.default_pipeline
    assert "unreadable" in " ".join(facts.not_read)


def test_an_omitted_default_branch_cannot_report_main_as_green() -> None:
    api = GitLabAPI(token="test", base_url="https://gitlab.com/api/v4")
    project = {"id": 42, "path_with_namespace": "acme/widgets", "path": "widgets"}
    with patch.object(api, "get_json", return_value=project):
        resolved = api.resolve_project("acme/widgets")
    assert resolved is not None
    with patch.object(_Client, "resolve_project", return_value=resolved):
        facts = _read(_Client())
    assert facts.default_branch == ""
    assert not facts.default_pipeline


def test_a_pipeline_response_for_another_branch_cannot_describe_the_default_branch() -> None:
    facts = _read(_Client(**{_TARGET: [{"ref": "elsewhere", "id": 18, "status": "success"}]}))
    assert not facts.default_pipeline
    assert "unreadable" in " ".join(facts.not_read)


def test_a_successful_pipeline_without_its_branch_is_unreadable() -> None:
    facts = _read(_Client(**{_TARGET: [{"status": "success"}]}))

    assert not facts.default_pipeline
    assert "unreadable" in " ".join(facts.not_read)


@pytest.mark.parametrize("draft", [None, "false"])
def test_failed_tests_are_unverified_when_the_open_state_is_incomplete(draft: object) -> None:
    detail = {
        "state": "opened",
        "draft": draft,
        "sha": _HEAD,
        "target_branch": "main",
        "head_pipeline": {"id": 4711, "sha": _HEAD},
    }
    facts = _read(_Client(**{_MERGE_REQUEST: detail}))

    assert not facts.failed_tests
    assert "unreadable" in " ".join(facts.not_read)


def test_failed_tests_are_read_at_a_verified_head_in_diff_refs() -> None:
    detail = {
        "state": "opened",
        "draft": False,
        "diff_refs": {"head_sha": _HEAD},
        "target_branch": "main",
        "head_pipeline": {"id": 4711, "sha": _HEAD},
    }

    assert _read(_Client(**{_MERGE_REQUEST: detail})).failed_tests == ("tests.widgets::test_renders", "test_boots")
