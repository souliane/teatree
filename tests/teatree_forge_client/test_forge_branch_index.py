import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from teatree.backends.gitlab.api import GitLabAPI
from teatree.backends.gitlab.client import GitLabCodeHost
from teatree.core.forge_pr_probe import PrProbeOutcome, find_open_pr_for_branch
from teatree.core.gates import forge_scan_index, orphan_guard
from teatree.core.gates.open_pr_teardown_gate import OpenPullRequestTeardownError, check_no_open_prs
from teatree.core.models import KnownIssue, Ticket, Worktree
from teatree.core.worktree import worktree_done
from teatree.forge_client import forge_branch_index
from teatree.forge_client.forge_branch_index import scope
from teatree.forge_client.pool.pool import ForgePool
from teatree.utils.git_run import run_with_status
from tests._cleanup_proof_kit import Repo, run_git
from tests._forge_pool_kit import StubBackend

FAKE_TOKEN = "test-token"


@pytest.fixture
def indexed_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Repo, StubBackend]:
    repo = Repo("project", tmp_path, tmp_path / "workspace")
    run_git(repo.clone, "remote", "set-url", "origin", "https://gitlab.forge.test/group/project.git")
    backend = StubBackend(
        responses={
            b"/projects/group%2Fproject ": b'{"id":1,"path_with_namespace":"group/project","path":"project"}',
            b"/merge_requests?": json.dumps(
                [{"source_branch": "feature/a", "web_url": "https://forge.test/mr/1"}]
            ).encode(),
        }
    )
    pool = ForgePool(inner=backend, resolve=lambda h, p: [(2, 1, 6, "", ("203.0.113.7", p))])
    monkeypatch.setattr(ForgePool, "_shared", pool)
    host = GitLabCodeHost(client=GitLabAPI(token=FAKE_TOKEN, base_url="https://gitlab.forge.test/api/v4"))
    monkeypatch.setattr("teatree.core.backend_factory.code_host_for_repo_from_overlay", lambda *a, **k: host)
    return repo, backend


def test_a_scope_lists_once_for_concurrent_branches_and_the_next_scope_refreshes(indexed_repo: tuple) -> None:
    repo, backend = indexed_repo
    with scope() as index:
        with ThreadPoolExecutor(max_workers=3) as threads:
            probes = list(threads.map(lambda b: index.open_pr(repo.clone, b), ["feature/a", "feature/b", "feature/c"]))
        with scope() as nested:
            assert nested is index
    assert [p.outcome for p in probes] == [PrProbeOutcome.FOUND, PrProbeOutcome.NONE, PrProbeOutcome.NONE]
    list_requests = [line for line in backend.request_lines if b"/merge_requests?" in line]
    assert len(list_requests) == 1
    assert b"state=opened" in list_requests[0]
    with scope():
        assert find_open_pr_for_branch(repo.clone, "feature/b").outcome is PrProbeOutcome.NONE
    assert sum(b"/merge_requests?" in line for line in backend.request_lines) == 2
    assert all(b"source_branch=" not in line for line in backend.request_lines)


@pytest.mark.parametrize(
    "reply",
    [
        b"{}",
        b"[1]",
        b'[{"source_branch":"other"}]',
        b'[{"web_url":"https://forge.test/mr/1"}]',
        b'[{"source_branch":"feature/a","web_url":"https://forge.test/mr/1"},1]',
    ],
)
def test_an_incomplete_list_never_proves_absence(indexed_repo: tuple, reply: bytes) -> None:
    repo, backend = indexed_repo
    backend.responses[b"/merge_requests?"] = reply
    with scope():
        assert find_open_pr_for_branch(repo.clone, "missing").is_unknown
        if b"feature/a" in reply:
            assert find_open_pr_for_branch(repo.clone, "feature/a").is_found


@pytest.mark.parametrize("reply", [b"{}", b"[]"])
def test_an_unresolved_project_is_unknown_and_does_not_list(indexed_repo: tuple, reply: bytes) -> None:
    repo, backend = indexed_repo
    backend.responses[b"/projects/group%2Fproject "] = reply
    with scope():
        assert find_open_pr_for_branch(repo.clone, "missing").is_unknown
    assert all(b"/merge_requests?" not in line for line in backend.request_lines)


@pytest.mark.parametrize("failure", ["connect", "http-status"])
def test_a_failed_list_reports_unknown_and_warns_once_per_repository(
    indexed_repo: tuple[Repo, StubBackend],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: str,
) -> None:
    repo, _backend = indexed_repo
    list_reads: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/merge_requests"):
            list_reads.append(request)
            if failure == "connect":
                message = "connection refused"
                raise httpx.ConnectError(message, request=request)
            httpx.Response(503, request=request).raise_for_status()
        return httpx.Response(200, json={"id": 1, "path_with_namespace": "group/project", "path": "project"})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(ForgePool.shared(), "client", client)
        with scope():
            probes = [find_open_pr_for_branch(repo.clone, branch) for branch in ("feature/a", "feature/b", "feature/c")]

    assert [probe.outcome for probe in probes] == [PrProbeOutcome.UNKNOWN] * 3
    assert list_reads
    warnings = [record for record in caplog.records if record.name == "teatree.forge_client.forge_branch_index"]
    assert len(warnings) == 1
    assert "could not read a complete open-MR list" in warnings[0].getMessage()
    assert str(repo.clone) in warnings[0].getMessage()


def test_unscoped_probes_still_query_each_branch(indexed_repo: tuple) -> None:
    repo, backend = indexed_repo
    for branch in ["feature/a", "feature/b"]:
        find_open_pr_for_branch(repo.clone, branch)
    assert sum(b"source_branch=" in line for line in backend.request_lines) == 2


@pytest.mark.django_db
class TestIndexedReachNotice:
    def test_index_reports_a_failed_snapshot_and_only_a_complete_snapshot_clears_the_notice(
        self,
        indexed_repo: tuple[Repo, StubBackend],
    ) -> None:
        repo, backend = indexed_repo
        fingerprint = "forge_pr_unreadable:gitlab.forge.test/group/project"
        backend.responses[b"/merge_requests?"] = b"{}"
        with scope():
            assert find_open_pr_for_branch(repo.clone, "missing").is_unknown
        notice = KnownIssue.objects.open().filter(fingerprint=fingerprint).first()

        backend.responses[b"/merge_requests?"] = b"{}"
        assert find_open_pr_for_branch(repo.clone, "missing").is_unknown
        direct = KnownIssue.objects.open().get(fingerprint=fingerprint)
        backend.responses[b"/merge_requests?"] = (
            b'[{"source_branch":"feature/a","web_url":"https://forge.test/mr/1"},1]'
        )
        with scope():
            assert find_open_pr_for_branch(repo.clone, "feature/a").is_found
        assert KnownIssue.objects.open().filter(pk=direct.pk).exists()

        backend.responses[b"/merge_requests?"] = b"[]"
        with scope():
            assert find_open_pr_for_branch(repo.clone, "missing").outcome is PrProbeOutcome.NONE
        direct.refresh_from_db()
        assert notice is not None
        assert direct.pk == notice.pk
        assert direct.resolved_at is not None


@pytest.fixture
def scan_rows(indexed_repo: tuple, tmp_path: Path) -> tuple[Repo, StubBackend, list[Worktree]]:
    repo, backend = indexed_repo
    rows = []
    for branch in ["feature/a", "feature/b", "feature/c"]:
        checkout = tmp_path / branch / "project"
        run_git(repo.clone, "worktree", "add", "-q", "-b", branch, str(checkout), "main")
        ticket = Ticket.objects.create(issue_url=f"https://example.test/issues/{branch[-1]}", state=Ticket.State.MERGED)
        rows.append(
            Worktree.objects.create(
                ticket=ticket,
                repo_path="project",
                branch=branch,
                overlay="no-such-overlay",
                extra={"clone_path": str(repo.clone), "worktree_path": str(checkout)},
            )
        )
    return repo, backend, rows


class TestForgeBranchIndex:
    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "reply",
        [
            b'[{"source_branch":"  ","web_url":"https://forge.test/mr/1"}]',
            b'[{"source_branch":"feature/a","web_url":"  "}]',
        ],
    )
    def test_a_blank_snapshot_field_keeps_teardown_blocked_and_the_notice_open(
        self, scan_rows: tuple[Repo, StubBackend, list[Worktree]], reply: bytes
    ) -> None:
        _repo, backend, (checkout, *_) = scan_rows
        backend.responses[b"/merge_requests?"] = b"{}"
        with scope(), pytest.raises(OpenPullRequestTeardownError):
            check_no_open_prs(checkout.ticket, [checkout], read_pr_state=lambda _: pytest.fail("no recorded PR"))
        notice = KnownIssue.objects.open().get(kind="forge_pr_unreadable")

        backend.responses[b"/merge_requests?"] = reply
        with scope(), pytest.raises(OpenPullRequestTeardownError):
            check_no_open_prs(checkout.ticket, [checkout], read_pr_state=lambda _: pytest.fail("no recorded PR"))
        assert KnownIssue.objects.open().get(kind="forge_pr_unreadable").pk == notice.pk

        backend.responses[b"/merge_requests?"] = b"[]"
        with scope():
            check_no_open_prs(checkout.ticket, [checkout], read_pr_state=lambda _: pytest.fail("no recorded PR"))
        notice.refresh_from_db()
        assert notice.resolved_at is not None

    @pytest.mark.django_db(transaction=True)
    def test_orphan_scan_batches_threads_and_origin_heads(
        self, scan_rows: tuple, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _repo, backend, rows = scan_rows
        backend.responses[b"/merge_requests?"] = b"[]"
        for row in rows:
            checkout = Path(row.extra["worktree_path"])
            (checkout / "change.txt").write_text(row.branch)
            run_git(checkout, "add", "change.txt")
            run_git(checkout, "commit", "-q", "-m", f"work on {row.branch}")
        remote_reads = []

        def read(*, repo: str, args: list[str], **kwargs: object):
            if args[:2] == ["ls-remote", "--heads"]:
                remote_reads.append(args)
                args = [*args[:2], str(scan_rows[0].remote), *args[3:]]
            return run_with_status(repo=repo, args=args, **kwargs)

        monkeypatch.setattr(forge_scan_index, "run_with_status", read)
        monkeypatch.setattr(orphan_guard, "run_with_status", read)
        reports = orphan_guard.find_orphans_in_workspace(rows=Worktree.objects.filter(pk__in=[r.pk for r in rows]))
        assert {r.branch for r in reports} == {"feature/a", "feature/b", "feature/c"}
        assert all(r.status is orphan_guard.BranchStatus.UNPUSHED_ORPHAN for r in reports)
        assert len(remote_reads) == 1
        list_requests = [line for line in backend.request_lines if b"/merge_requests?" in line]
        assert len(list_requests) == 1
        assert b"state=opened" in list_requests[0]
        assert all(b"source_branch=" not in line for line in backend.request_lines)
        assert forge_branch_index.current() is None

    @pytest.mark.django_db
    def test_the_done_worktree_scan_shares_the_index_and_keeps_open_work(self, scan_rows: tuple) -> None:
        repo, backend, rows = scan_rows
        outcomes = worktree_done.reap_done_worktrees_detailed(repo.workspace, dry_run=True)
        assert len(outcomes) == 3
        assert all(outcome.action != "wiped" for outcome in outcomes)
        assert Path(rows[0].extra["worktree_path"]).is_dir()
        assert sum(b"/merge_requests?" in line for line in backend.request_lines) == 1
        assert all(b"source_branch=" not in line for line in backend.request_lines)
        assert forge_branch_index.current() is None

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        ("needle", "reply"),
        [
            (b"/projects/group%2Fproject ", b"{}"),
            (b"/merge_requests?", b"{}"),
            (b"/merge_requests?", b"[1]"),
        ],
        ids=["unresolved-project", "list-is-not-an-array", "list-row-is-not-a-merge-request"],
    )
    def test_an_unreadable_scan_reports_unknown_and_warns_once(
        self, scan_rows: tuple, caplog: pytest.LogCaptureFixture, needle: bytes, reply: bytes
    ) -> None:
        repo, backend, rows = scan_rows
        backend.responses[needle] = reply
        for row in rows:
            checkout = Path(row.extra["worktree_path"])
            (checkout / "unique.txt").write_text(row.branch)
            run_git(checkout, "add", "unique.txt")
            run_git(checkout, "commit", "-q", "-m", f"unique {row.branch}")
        other = Repo("second", repo.root, repo.workspace)
        (other.clone / "unique.txt").write_text("second repository")
        run_git(other.clone, "add", "unique.txt")
        run_git(other.clone, "commit", "-q", "-m", "unique second repository work")
        run_git(other.clone, "remote", "set-url", "origin", "https://gitlab.forge.test/group/project.git")
        with scope():
            reports = [orphan_guard.classify_branch(str(repo.clone), row.branch) for row in rows]
            reports.extend(orphan_guard.classify_branch(str(other.clone), "main") for _ in rows)
        assert all(report.status is orphan_guard.BranchStatus.PR_UNKNOWN and not report.is_orphan for report in reports)
        warnings = [
            record
            for record in caplog.records
            if record.name in {"teatree.forge_client.forge_branch_index", "teatree.core.gates.orphan_guard"}
        ]
        assert len(warnings) == 2
        assert all(record.name == "teatree.forge_client.forge_branch_index" for record in warnings)
        assert all(any(str(clone) in record.getMessage() for record in warnings) for clone in (repo.clone, other.clone))


@pytest.mark.parametrize("cause", ["non-gitlab", "unreadable-origin", "empty-branch"])
@pytest.mark.parametrize("prior_failure", [False, True], ids=["fresh", "after-index-failure"])
def test_scoped_unknown_without_an_index_warning_still_warns(
    indexed_repo: tuple[Repo, StubBackend], cause: str, caplog: pytest.LogCaptureFixture, *, prior_failure: bool
) -> None:
    repo, backend = indexed_repo
    (repo.clone / "unique.txt").write_text(cause)
    run_git(repo.clone, "add", "unique.txt")
    run_git(repo.clone, "commit", "-q", "-m", "unique branch work")
    classification = orphan_guard.prefilter_branch_commits_by_subject(str(repo.clone), "main")
    branch = "" if cause == "empty-branch" else "main"
    # An empty ref has no git history; supply HEAD's history to reach the probe.
    history = (
        patch.object(orphan_guard, "prefilter_branch_commits_by_subject", return_value=classification)
        if not branch
        else nullcontext()
    )
    with (
        history,
        patch("teatree.core.worktree.branch_classification.gitlab_cli_env", return_value=None),
        scope() as index,
    ):
        if prior_failure:
            backend.responses[b"/merge_requests?"] = b"{}"
            assert index.open_pr(repo.clone, "missing").is_unknown
            caplog.clear()
        if cause == "non-gitlab":
            run_git(repo.clone, "remote", "set-url", "origin", "https://github.com/example/project.git")
        elif cause == "unreadable-origin":
            run_git(repo.clone, "remote", "remove", "origin")
            run_git(repo.clone, "update-ref", "refs/remotes/origin/main", "HEAD~1")
        report = orphan_guard.classify_branch(str(repo.clone), branch)
    assert report.status is orphan_guard.BranchStatus.PR_UNKNOWN
    warnings = [record for record in caplog.records if record.name == "teatree.core.gates.orphan_guard"]
    assert len(warnings) == 1
    assert "could not read" in warnings[0].getMessage()
    assert not any(record.name == "teatree.forge_client.forge_branch_index" for record in caplog.records)


@pytest.mark.parametrize("continuation", [b"bad", b"2"])
def test_malformed_or_exhausted_pagination_is_unknown(
    indexed_repo: tuple, monkeypatch: pytest.MonkeyPatch, continuation: bytes
) -> None:
    repo, backend = indexed_repo
    backend.response_headers = b"x-next-page: " + continuation + b"\r\n"
    monkeypatch.setattr("teatree.backends.gitlab.http_client._MAX_PAGES", 2)
    with scope():
        assert find_open_pr_for_branch(repo.clone, "absent").is_unknown


def test_a_scope_makes_only_the_index_list_strict(indexed_repo: tuple) -> None:
    repo, backend = indexed_repo
    backend.responses[b"/pipelines?"] = b"{}"
    client = GitLabAPI(token=FAKE_TOKEN, base_url="https://gitlab.forge.test/api/v4")
    with scope():
        assert client.get_json_paginated("projects/1/pipelines?per_page=1") == []
        backend.responses[b"/merge_requests?"] = b"{}"
        assert find_open_pr_for_branch(repo.clone, "absent").is_unknown


def test_an_unconfigured_host_is_unknown(indexed_repo: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, backend = indexed_repo
    monkeypatch.setattr("teatree.core.backend_factory.code_host_for_repo_from_overlay", lambda *a, **k: None)
    with scope():
        assert find_open_pr_for_branch(repo.clone, "feature/a").is_unknown
    assert backend.request_lines == []


def test_empty_branch_is_unknown_and_non_gitlab_origin_falls_back(indexed_repo: tuple) -> None:
    repo, backend = indexed_repo
    with scope() as index:
        assert index.open_pr(repo.clone, "").is_unknown
        run_git(repo.clone, "remote", "set-url", "origin", str(repo.remote))
        assert index.open_pr(repo.clone, "feature/a") is None
        assert find_open_pr_for_branch(repo.clone, "feature/a").outcome is PrProbeOutcome.NONE
    assert backend.request_lines == []


def test_a_complete_list_has_no_overlay_row_cap(indexed_repo: tuple) -> None:
    repo, backend = indexed_repo
    backend.responses[b"/merge_requests?"] = json.dumps(
        [{"source_branch": "feature/a", "web_url": "https://forge.test/mr/1"}] * 10_000
    ).encode()
    with scope():
        assert find_open_pr_for_branch(repo.clone, "absent").outcome is PrProbeOutcome.NONE
        assert find_open_pr_for_branch(repo.clone, "feature/a").is_found
