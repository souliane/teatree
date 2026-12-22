"""Tests for the GitLab CI backend."""

from unittest.mock import MagicMock, patch

import pytest

from teatree.backends.gitlab.api import GitLabAPI, ProjectInfo
from teatree.backends.gitlab.ci import GitLabCIService, JobTrace, _extract_error_tail
from teatree.core.backend_protocols import PipelineRead


def _make_client(*, project: ProjectInfo | None = None) -> tuple[GitLabAPI, MagicMock]:
    client = MagicMock(spec=GitLabAPI)
    client.token = "test-token"
    client.base_url = "https://gitlab.com/api/v4"
    if project:
        client.resolve_project.return_value = project
    else:
        client.resolve_project.return_value = None
    return client, client


def _project() -> ProjectInfo:
    return ProjectInfo(project_id=42, path_with_namespace="org/repo", short_name="repo")


def test_cancel_pipelines_delegates_to_gitlab_api() -> None:
    client, mock = _make_client(project=_project())
    mock.cancel_pipelines.return_value = [100, 101]
    service = GitLabCIService(client=client)

    result = service.cancel_pipelines(project="org/repo", ref="main")

    assert result == [100, 101]
    mock.cancel_pipelines.assert_called_once_with(42, "main")


def test_cancel_pipelines_returns_empty_for_unknown_project() -> None:
    client, _ = _make_client()
    service = GitLabCIService(client=client)

    result = service.cancel_pipelines(project="unknown/repo", ref="main")

    assert result == []


def test_fetch_failed_tests_extracts_from_test_report() -> None:
    client, mock = _make_client(project=_project())
    mock.get_json.side_effect = [
        [{"id": 500, "ref": "main"}],  # latest pipeline
        {  # test report
            "test_suites": [
                {
                    "test_cases": [
                        {"status": "success", "classname": "tests.test_a", "name": "test_ok"},
                        {"status": "failed", "classname": "tests.test_b", "name": "test_broken"},
                    ],
                },
            ],
        },
    ]
    service = GitLabCIService(client=client)

    result = service.fetch_failed_tests(project="org/repo", ref="main")

    assert result == PipelineRead(findings=("tests.test_b::test_broken",))


def test_fetch_failed_tests_counts_an_errored_case_as_failed() -> None:
    client, mock = _make_client(project=_project())
    mock.get_json.side_effect = [
        [{"id": 500, "ref": "main"}],
        {"test_suites": [{"test_cases": [{"status": "error", "classname": "tests.test_c", "name": "test_setup"}]}]},
    ]
    service = GitLabCIService(client=client)

    result = service.fetch_failed_tests(project="org/repo", ref="main")

    assert result == PipelineRead(findings=("tests.test_c::test_setup",))


def test_fetch_failed_tests_is_unreadable_for_no_pipeline() -> None:
    client, mock = _make_client(project=_project())
    mock.get_json.return_value = []
    service = GitLabCIService(client=client)

    result = service.fetch_failed_tests(project="org/repo", ref="main")

    assert result == PipelineRead(unreadable_reason="no pipeline found for ref: main")


def test_fetch_failed_tests_is_unreadable_when_the_pipeline_published_no_test_report() -> None:
    client, mock = _make_client(project=_project())
    mock.get_json.side_effect = [[{"id": 500, "ref": "main"}], {"total_count": 0, "test_suites": []}]
    service = GitLabCIService(client=client)

    result = service.fetch_failed_tests(project="org/repo", ref="main")

    assert result == PipelineRead(unreadable_reason="pipeline 500 published no test report")


def test_fetch_failed_tests_reads_a_green_report_as_clean() -> None:
    client, mock = _make_client(project=_project())
    mock.get_json.side_effect = [
        [{"id": 500, "ref": "main"}],
        {"test_suites": [{"test_cases": [{"status": "success", "name": "test_ok"}]}]},
    ]
    service = GitLabCIService(client=client)

    result = service.fetch_failed_tests(project="org/repo", ref="main")

    assert result == PipelineRead()


def test_fetch_pipeline_errors_extracts_from_failed_jobs() -> None:
    client, mock = _make_client(project=_project())
    mock.get_json.return_value = [{"id": 600, "ref": "main"}]  # latest pipeline
    mock.get_json_paginated.return_value = [
        {"id": 1, "name": "test", "status": "failed"},
        {"id": 2, "name": "lint", "status": "success"},
    ]

    with patch.object(
        service := GitLabCIService(client=client), "_get_job_trace", return_value=JobTrace(text="FAILED in test_foo")
    ):
        result = service.fetch_pipeline_errors(project="org/repo", ref="main")

    assert len(result.findings) == 1
    assert "test" in result.findings[0]


def test_trigger_pipeline_posts_to_api() -> None:
    client, mock = _make_client(project=_project())
    mock.post_json.return_value = {"id": 700, "web_url": "https://gitlab.com/pipelines/700"}
    service = GitLabCIService(client=client)

    result = service.trigger_pipeline(project="org/repo", ref="develop", variables={"E2E": "true"})

    assert result["id"] == 700
    mock.post_json.assert_called_once()
    call_args = mock.post_json.call_args
    assert call_args[0][0] == "projects/42/pipeline"
    payload = call_args[0][1]
    assert payload["ref"] == "develop"


def test_quality_check_returns_test_counts() -> None:
    client, mock = _make_client(project=_project())
    mock.get_json.side_effect = [
        [{"id": 800, "status": "success", "ref": "main"}],  # latest pipeline
        {  # test report
            "total_count": 100,
            "success_count": 95,
            "failed_count": 5,
            "error_count": 0,
        },
    ]
    service = GitLabCIService(client=client)

    result = service.quality_check(project="org/repo", ref="main")

    assert result["total_count"] == 100
    assert result["failed_count"] == 5


def test_extract_error_tail_finds_error_section() -> None:
    trace = "line 1\nline 2\nFAILED test_foo.py\nassert 1 == 2\nline 5"
    result = _extract_error_tail(trace, max_lines=10)

    assert "FAILED" in result
    assert "assert" in result


def test_extract_error_tail_falls_back_to_last_lines() -> None:
    trace = "\n".join(f"line {i}" for i in range(100))
    result = _extract_error_tail(trace, max_lines=5)

    assert result.count("\n") == 4  # 5 lines


def test_extract_error_tail_truncates_at_max_lines() -> None:
    # Build a trace where every line matches the error pattern, exceeding max_lines
    trace = "\n".join(f"ERROR at step {i}" for i in range(20))
    result = _extract_error_tail(trace, max_lines=3)

    assert result.count("\n") == 2  # exactly 3 lines


def test_fetch_pipeline_errors_is_unreadable_for_unknown_project() -> None:
    client, _ = _make_client()
    service = GitLabCIService(client=client)

    result = service.fetch_pipeline_errors(project="unknown/repo", ref="main")

    assert result == PipelineRead(unreadable_reason="could not resolve project: unknown/repo")


def test_fetch_pipeline_errors_is_unreadable_for_no_pipeline() -> None:
    client, mock = _make_client(project=_project())
    mock.get_json.return_value = []  # empty pipeline list
    service = GitLabCIService(client=client)

    result = service.fetch_pipeline_errors(project="org/repo", ref="main")

    assert result == PipelineRead(unreadable_reason="no pipeline found for ref: main")


def test_latest_pipeline_url_encodes_ref_with_plus() -> None:
    # A '+' in a ref decodes to a space server-side, so it must be percent-encoded.
    client, mock = _make_client(project=_project())
    mock.get_json.return_value = [{"id": 900, "ref": "release+1.2"}]
    service = GitLabCIService(client=client)

    service.quality_check(project="org/repo", ref="release+1.2")

    endpoint = mock.get_json.call_args_list[0][0][0]
    assert "ref=release%2B1.2" in endpoint
    assert "ref=release+1.2" not in endpoint


def test_latest_pipeline_url_encodes_ref_with_slash() -> None:
    client, mock = _make_client(project=_project())
    mock.get_json.return_value = [{"id": 901, "ref": "feature/abc"}]
    service = GitLabCIService(client=client)

    service.quality_check(project="org/repo", ref="feature/abc")

    endpoint = mock.get_json.call_args_list[0][0][0]
    assert "ref=feature%2Fabc" in endpoint


def test_fetch_pipeline_errors_returns_empty_when_no_jobs() -> None:
    client, mock = _make_client(project=_project())
    mock.get_json.return_value = [{"id": 600, "ref": "main"}]  # latest pipeline
    mock.get_json_paginated.return_value = []  # paginated helper owns the list contract
    service = GitLabCIService(client=client)

    result = service.fetch_pipeline_errors(project="org/repo", ref="main")

    assert result == PipelineRead()


def test_fetch_pipeline_errors_reports_a_failed_job_whose_trace_is_unreadable() -> None:
    """An unread trace is a visible error — dropping the job reads as "no failures"."""
    client, mock = _make_client(project=_project())
    mock.get_json.return_value = [{"id": 600, "ref": "main"}]  # latest pipeline
    mock.get_json_paginated.return_value = [{"id": 1, "name": "test", "status": "failed"}]

    unreadable = JobTrace(unreadable_reason="HTTP 403")
    with patch.object(service := GitLabCIService(client=client), "_get_job_trace", return_value=unreadable):
        result = service.fetch_pipeline_errors(project="org/repo", ref="main")

    assert result == PipelineRead(findings=("Job test failed: trace unreadable (HTTP 403)",))


def test_fetch_failed_tests_is_unreadable_for_unknown_project() -> None:
    client, _ = _make_client()
    service = GitLabCIService(client=client)

    result = service.fetch_failed_tests(project="unknown/repo", ref="main")

    assert result == PipelineRead(unreadable_reason="could not resolve project: unknown/repo")


def test_fetch_failed_tests_is_unreadable_when_report_not_a_dict() -> None:
    client, mock = _make_client(project=_project())
    mock.get_json.side_effect = [
        [{"id": 500, "ref": "main"}],  # latest pipeline
        [{"not": "a dict"}],  # test report is a list, not a dict
    ]
    service = GitLabCIService(client=client)

    result = service.fetch_failed_tests(project="org/repo", ref="main")

    assert result == PipelineRead(unreadable_reason="pipeline 500's test report is not a JSON object")


def test_fetch_failed_tests_handles_non_dict_suite_and_case() -> None:
    client, mock = _make_client(project=_project())
    mock.get_json.side_effect = [
        [{"id": 500, "ref": "main"}],  # latest pipeline
        {
            "test_suites": [
                "not-a-dict",  # non-dict suite gets skipped
                {
                    "test_cases": [
                        "not-a-dict",  # non-dict case gets skipped
                        {"status": "failed", "name": "test_only_name"},  # no classname
                    ],
                },
            ],
        },
    ]
    service = GitLabCIService(client=client)

    result = service.fetch_failed_tests(project="org/repo", ref="main")

    assert result.findings == ("test_only_name",)
    assert result.unreadable_reason


def test_trigger_pipeline_returns_error_for_unknown_project() -> None:
    client, _ = _make_client()
    service = GitLabCIService(client=client)

    result = service.trigger_pipeline(project="unknown/repo", ref="main")

    assert result == {"error": "Could not resolve project: unknown/repo"}


def test_trigger_pipeline_without_variables() -> None:
    client, mock = _make_client(project=_project())
    mock.post_json.return_value = {"id": 701}
    service = GitLabCIService(client=client)

    result = service.trigger_pipeline(project="org/repo", ref="main")

    assert result["id"] == 701
    payload = mock.post_json.call_args[0][1]
    assert "variables" not in payload


def test_trigger_pipeline_returns_empty_dict_when_post_returns_none() -> None:
    client, mock = _make_client(project=_project())
    mock.post_json.return_value = None
    service = GitLabCIService(client=client)

    result = service.trigger_pipeline(project="org/repo", ref="main")

    assert result == {}


def test_quality_check_returns_error_for_unknown_project() -> None:
    client, _ = _make_client()
    service = GitLabCIService(client=client)

    result = service.quality_check(project="unknown/repo", ref="main")

    assert result == {"error": "Could not resolve project: unknown/repo"}


def test_quality_check_returns_error_for_no_pipeline() -> None:
    client, mock = _make_client(project=_project())
    mock.get_json.return_value = []  # no pipelines
    service = GitLabCIService(client=client)

    result = service.quality_check(project="org/repo", ref="main")

    assert result == {"error": "No pipeline found for ref: main"}


def test_quality_check_returns_status_when_report_not_a_dict() -> None:
    client, mock = _make_client(project=_project())
    mock.get_json.side_effect = [
        [{"id": 800, "status": "running", "ref": "main"}],  # latest pipeline
        [{"not": "a dict"}],  # test report is a list, not a dict
    ]
    service = GitLabCIService(client=client)

    result = service.quality_check(project="org/repo", ref="main")

    assert result == {"pipeline_id": 800, "status": "running"}


def test_get_job_trace_is_unreadable_without_token() -> None:
    client, mock = _make_client(project=_project())
    mock.token = ""
    service = GitLabCIService(client=client)

    result = service._get_job_trace(42, 1)

    assert not result.ok
    assert "no GitLab token" in result.unreadable_reason


def test_get_job_trace_returns_text_on_success(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx as _httpx

    client, _mock = _make_client(project=_project())
    service = GitLabCIService(client=client)

    def fake_get(_client: _httpx.Client, url: str, *, headers: dict[str, str], timeout: float) -> MagicMock:
        resp = MagicMock()
        resp.is_success = True
        resp.text = "Job output trace here"
        return resp

    monkeypatch.setattr(_httpx.Client, "get", fake_get)

    result = service._get_job_trace(42, 1)

    assert result.ok
    assert result.text == "Job output trace here"


def test_get_job_trace_reports_the_status_on_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx as _httpx

    client, _mock = _make_client(project=_project())
    service = GitLabCIService(client=client)

    def fake_get(_client: _httpx.Client, url: str, *, headers: dict[str, str], timeout: float) -> MagicMock:
        resp = MagicMock()
        resp.is_success = False
        resp.status_code = 403
        return resp

    monkeypatch.setattr(_httpx.Client, "get", fake_get)

    result = service._get_job_trace(42, 1)

    assert not result.ok
    assert result.unreadable_reason == "HTTP 403"


def test_default_client_is_created_when_none_provided() -> None:
    service = GitLabCIService()

    assert isinstance(service._client, GitLabAPI)


def test_fetch_pipeline_errors_paginates_jobs_beyond_first_page() -> None:
    """A failed job past the first jobs page must still surface an error.

    A non-paginated GET caps the jobs list at per_page=100; a job that failed
    but sits on page 2 would be silently dropped from the error report.
    """
    page1 = [{"id": i, "name": f"job{i}", "status": "success"} for i in range(100)]
    page2 = [{"id": 100, "name": "test", "status": "failed"}]

    def _http_side_effect(url: str, **_: object) -> MagicMock:
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        if "/jobs" in url:
            if "page=2" in url:
                resp.json.return_value = page2
                resp.headers = {"x-next-page": ""}
            else:
                resp.json.return_value = page1
                resp.headers = {"x-next-page": "2"}
        else:  # latest pipeline list
            resp.json.return_value = [{"id": 600, "ref": "main"}]
            resp.headers = {"x-next-page": ""}
        return resp

    api = GitLabAPI(token="tok", base_url="https://gitlab.example.com/api/v4")
    with (
        patch("httpx.Client.get", side_effect=_http_side_effect),
        patch.object(api, "resolve_project", return_value=_project()),
    ):
        service = GitLabCIService(client=api)
        with patch.object(service, "_get_job_trace", return_value=JobTrace(text="FAILED in test_foo")):
            result = service.fetch_pipeline_errors(project="org/repo", ref="main")

    assert len(result.findings) == 1
    assert "test" in result.findings[0]


@pytest.mark.parametrize(
    "report",
    [
        {"test_suites": "unavailable"},
        {"test_suites": [{"test_cases": None}]},
        {"test_suites": [{"test_cases": [{"name": "ungraded"}]}]},
        {"test_suites": [{"test_cases": [{"status": "failed", "name": None}]}]},
        {"failed_count": 1, "test_suites": [{"test_cases": [{"status": "success", "name": "ok"}]}]},
    ],
)
def test_incomplete_test_reports_never_certify_the_pipeline_clean(report: object) -> None:
    client, mock = _make_client(project=_project())
    mock.get_json.side_effect = [[{"id": 500, "ref": "main"}], report]
    result = GitLabCIService(client=client).fetch_failed_tests(project="org/repo", ref="main")
    assert result.findings == ()
    assert result.unreadable_reason


def test_a_null_classname_leaves_the_test_name_unqualified() -> None:
    client, mock = _make_client(project=_project())
    case = {"status": "error", "classname": None, "name": "test_setup"}
    mock.get_json.side_effect = [[{"id": 500, "ref": "main"}], {"test_suites": [{"test_cases": [case]}]}]
    result = GitLabCIService(client=client).fetch_failed_tests(project="org/repo", ref="main")
    assert result == PipelineRead(findings=("test_setup",))


def test_an_unreadable_report_is_a_ci_read_result() -> None:
    client, mock = _make_client(project=_project())
    mock.get_json.side_effect = [[{"id": 500, "ref": "main"}], ConnectionError("closed")]
    result = GitLabCIService(client=client).fetch_failed_tests(project="org/repo", ref="main")
    assert result.findings == ()
    assert "ConnectionError" in result.unreadable_reason


def test_a_malformed_classname_preserves_the_known_failure_name() -> None:
    client, mock = _make_client(project=_project())
    case = {"status": "failed", "classname": ["corrupt"], "name": "test_save"}
    mock.get_json.side_effect = [[{"id": 500, "ref": "main"}], {"test_suites": [{"test_cases": [case]}]}]
    result = GitLabCIService(client=client).fetch_failed_tests(project="org/repo", ref="main")
    assert result.findings == ("test_save",)
    assert result.unreadable_reason
