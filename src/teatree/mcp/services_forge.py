"""Forge (github, gitlab) MCP tool groups — reads + gated issue writes.

One registrar, selected by the declared :class:`~teatree.backends.types.Service`, serves the
:class:`~teatree.core.backend_protocols.CodeHostBackend`. The client is resolved
through :data:`teatree.mcp.service_resolver.FORGE_CLIENTS` (a core
seam), never a direct ``teatree.backends.github`` / ``gitlab`` import, so the
transport-boundary fitness test holds and every forge gate the factory wires
stays intact.

``<forge>_issue_create``, ``<forge>_issue_note``, ``<forge>_issue_close`` and ``<forge>_issue_labels``
are entirely the issue-hygiene facade's (:mod:`teatree.core.issue_hygiene`) MCP face:
create judges the closest open tickets before it files (two-phase, so the dedupe cannot
be skipped), note routes a requirement into the DESCRIPTION where a lane reads
it, close records its rationale under the "Closed" heading before closing
with no comment, and labels adds or removes labels on an issue we filed. The facade
itself routes every outbound body through the
SHARED core forge-write seam (:func:`teatree.core.send_proxy.route_forge_write`)
— the SAME seam the dream loop and the ``t3`` CLI writers use — so the
public-repo leak gate, the self-authored-issue guard, and the send-proxy
chokepoint fire identically on every surface. There is no blind whole-body
replace tool: the facade's only description mutation is a compare-and-append,
never a write computed from a stale read. The whole group registers only when
its ``Service`` is declared, so an undeclared forge exposes no write tool
(fail-closed).
"""

import logging
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Any, Literal, TypedDict

from asgiref.sync import sync_to_async
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from teatree.backends.types import Service
from teatree.core.backend_protocols import CodeHostBackend, IssueCloseReason
from teatree.core.intake.forge_payload import web_url_of
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.overlay_repos import issue_project_slugs
from teatree.mcp.access import current_caller
from teatree.mcp.forge_read_scope import ForgeReadScope, register_read
from teatree.mcp.service_resolver import FORGE_CLIENTS, declaring_overlay_entries, no_configured_client_message
from teatree.mcp.write_tool_run import run_command
from teatree.utils.git_forge import FORGE_PATH
from teatree.utils.pr_ref import PrRef
from teatree.utils.repo_argument import has_dot_segment
from teatree.utils.url_slug import pr_ref_from_url

if TYPE_CHECKING:
    from collections.abc import Callable

    from teatree.core.issue_hygiene import CreateOutcome

logger = logging.getLogger(__name__)

_WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False)
_DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True)
_ISSUE_SEARCH_LIMIT = 10


def _forge_client(service: Service) -> CodeHostBackend:
    return FORGE_CLIENTS[service].resolve()


def _project_client(service: Service, repo: str) -> CodeHostBackend:
    """The forge client once *repo* names a project: an unknown path is an error naming it, never an empty list."""
    client = _forge_client(service)
    if error := client.get_repo(repo=repo).get("error"):
        raise ToolError(str(error))
    return client


def _assigned_issues(service: Service, assignee: str) -> list[dict[str, Any]]:
    """GitLab.com refuses a global issue search: each declaring overlay lists its own projects with its own client."""
    forge = FORGE_CLIENTS[service]
    issues: dict[str, dict[str, Any]] = {}
    failures: list[str] = []
    listed_overlays = 0
    for name, overlay in declaring_overlay_entries(forge.service):
        step = "client construction"
        try:
            if (client := forge.build(name)) is None:
                continue
            step = "project scope"
            slugs = issue_project_slugs(overlay)
            step = "listing"
            listed = client.list_assigned_issues(assignee=assignee, repo_slugs=slugs)
        except Exception as exc:
            logger.exception("overlay %s could not list its assigned %s issues (%s)", name, service.value, step)
            failures.append(f"{name} ({step}: {type(exc).__name__}: {exc})")
            continue
        listed_overlays += 1
        for issue in listed:
            issues.setdefault(web_url_of(issue), issue)
    if failures:
        msg = f"Incomplete assigned {service.value} issue listing: {'; '.join(failures)}"
        raise ToolError(msg)
    if not listed_overlays:
        raise ToolError(no_configured_client_message(forge.description))
    return list(issues.values())


async def _run_hygiene_write(work: "Callable[[], dict[str, Any]]") -> dict[str, Any]:
    """Run *work* off-thread, translating a facade refusal into a ``ToolError``.

    In this server, an unexpected tool exception arrives as an
    ``UnexpectedToolError`` with a redacted, capped crash reason — an agent calling
    a hygiene write tool would lose the full refusal it needs
    to self-correct (missing judgment, external ticket, sweep comment, leak block).
    """
    from teatree.core.issue_hygiene import IssueWriteConflictError, SweepCommentRefusedError
    from teatree.core.self_forge_identities import ExternalIssueRefusedError
    from teatree.core.send_proxy import OutboundBlockedError

    try:
        return await sync_to_async(work, thread_sensitive=True)()
    except (
        ExternalIssueRefusedError,
        SweepCommentRefusedError,
        IssueWriteConflictError,
        OutboundBlockedError,
        ValueError,
    ) as exc:
        raise ToolError(str(exc)) from exc


def _unless_starting(
    work: "Callable[[], dict[str, Any]]", *, repo: str, labels: list[str] | None
) -> "Callable[[], dict[str, Any]]":
    """*work* behind the refusal of the label that starts the new issue without its start card."""

    def refuse_then_work() -> dict[str, Any]:
        from teatree.core.intake.factory_admission import refuse_standing_start_labels

        refuse_standing_start_labels(where=f"a new issue in {repo}", add=labels or ())
        return work()

    return refuse_then_work


def _pr_snapshot(service: Service, *, repo: str, pr_iid: int, pr_url: str) -> dict[str, Any]:
    client = _forge_client(service)
    merge_state = client.fetch_pr_merge_state(slug=repo, pr_id=pr_iid)
    approvals = client.get_mr_approvals(repo=repo, pr_iid=pr_iid)
    return {
        "open_state": client.get_pr_open_state(pr_url=pr_url).value,
        "state": merge_state.state,
        "merged": merge_state.is_merged,
        "merge_commit_oid": merge_state.merge_commit_oid,
        "draft": client.fetch_pr_draft_state(slug=repo, pr_id=pr_iid).value,
        "author": client.get_pr_author(pr_url=pr_url),
        "approvals_left": approvals["approvals_left"],
        "approved_by": approvals["approved_by"],
        "unresolved_resolvable": approvals["unresolved_resolvable"],
    }


def _register(server: MCPServer, service: Service, prefix: str) -> None:
    def current_user() -> str:
        """The authenticated handle on this forge."""
        return _forge_client(service).current_user()

    def my_prs(author: str, *, updated_after: str = "") -> list[dict[str, Any]]:
        """Open PRs/MRs authored by *author*; *updated_after* keeps only those updated since."""
        return _forge_client(service).list_my_prs(author=author, updated_after=updated_after or None)

    def review_requested(reviewer: str, *, updated_after: str = "") -> list[dict[str, Any]]:
        """PRs/MRs awaiting *reviewer*."""
        return _forge_client(service).list_review_requested_prs(reviewer=reviewer, updated_after=updated_after or None)

    def pr_author(pr_url: str) -> str:
        """One PR's author."""
        return _forge_client(service).get_pr_author(pr_url=pr_url)

    def pr_comments(repo: str, pr_iid: int) -> list[dict[str, Any]]:
        """One PR's comments."""
        return _forge_client(service).list_pr_comments(repo=repo, pr_iid=pr_iid)

    def issue(issue_url: str) -> dict[str, Any]:
        """One issue."""
        return _forge_client(service).get_issue(issue_url)

    def issue_comments(issue_url: str) -> list[dict[str, Any]]:
        """One issue's comments."""
        return _forge_client(service).list_issue_comments(issue_url=issue_url)

    for read in (current_user, pr_author, pr_comments, issue, issue_comments):
        register_read(server, service, prefix, read)
    for listing in (my_prs, review_requested):
        register_read(server, service, prefix, listing, spans_repositories=True)
    _register_search_reads(server, service, prefix)
    _register_pr_reads(server, service, prefix)
    _register_issue_writes(server, service, prefix)


def _remember_if_filed(outcome: "CreateOutcome") -> None:
    if outcome.kind == "created_new":
        current_caller().remember_filed_issue(outcome.issue_url)


def _register_issue_writes(server: MCPServer, service: Service, prefix: str) -> None:
    async def issue_create(
        repo: str,
        title: str,
        body: str,
        *,
        labels: list[str] | None = None,
        dedupe: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """File an issue — but only after the closest open tickets on *repo* have been judged.

        Two phases, because a dedupe an agent can skip is a dedupe that does not
        happen. Call it WITHOUT *dedupe* and nothing is written: the closest open tickets
        come back as ``candidates``, counts, and their ``snapshot``. Judge each
        one and call again with ``dedupe={"snapshot": [...], "decisions": [...]}`` —
        one ``fits`` folds the request into that ticket's description instead of
        filing, and every rejection's reason is kept in a private audit row. A ticket
        filed in between that enters the closest set makes the outcome ``stale_snapshot`` and you judge
        again. The two travel as one argument because a judgment set without the
        candidate set it was made against cannot be checked for completeness. Keep title and body
        identical across both calls or the closest set may change and return ``stale_snapshot``.
        Title, body and labels are leak-scrubbed (a customer codename bound for a
        public forge is REFUSED) and audited.
        """

        def _prepare() -> dict[str, Any]:
            from teatree.core.issue_writes.issue_candidate_selection import closest_open_candidates

            candidates = closest_open_candidates(host=_forge_client(service), repo=repo, title=title, body=body)
            closest = candidates.closest
            return {
                "outcome": "judgment_required",
                "candidates": candidates.closest_summaries(),
                "snapshot": list(closest),
                "open_count": len(candidates.all_open),
                "compared": len(closest),
                "instructions": (
                    f"Nothing was written. {len(candidates.all_open) - len(closest)} open tickets were not compared. "
                    "Keep title and body unchanged; judge every returned candidate, then "
                    "call again with dedupe={'snapshot': "
                    "<this snapshot>, 'decisions': [{'url': ..., 'fits': bool, 'reason': '<why not>'}]}. "
                    "One returned candidate fits -> the request is appended to that ticket's description; "
                    "none fits -> a new "
                    "ticket is filed with the supplied body; judgments are kept privately."
                ),
            }

        def _commit() -> dict[str, Any]:
            from teatree.core.issue_hygiene import CreateDecision, IssueDraft, create_or_extend

            draft = IssueDraft(
                repo=repo,
                title=title,
                body=body,
                labels=tuple(labels or ()),
                action=f"{prefix}_issue_create",
                forge=prefix,
            )
            from teatree.core.issue_writes.issue_origin import asked_by_a_person

            with asked_by_a_person(current_caller().request()):
                outcome = create_or_extend(
                    host=_forge_client(service),
                    draft=draft,
                    decisions=[CreateDecision.from_wire(entry) for entry in (dedupe or {}).get("decisions") or []],
                    snapshot_urls=dedupe.get("snapshot") if dedupe else None,
                )
            _remember_if_filed(outcome)
            return {"outcome": outcome.kind, "issue_url": outcome.issue_url, "unjudged": list(outcome.unjudged)}

        work = _prepare if dedupe is None else _commit
        return await _run_hygiene_write(_unless_starting(work, repo=repo, labels=labels))

    async def issue_note(issue_url: str, purpose: str, body: str, *, sweep_run_id: str = "") -> dict[str, Any]:
        """Record a note where its *purpose* belongs — description for a requirement, comment for status.

        requirement / change_request / scope_change / decision write under undated headings in the issue description.
        status / evidence post a comment. A *sweep_run_id* refuses every comment. Only the owner's / factory bot's
        own issues may be changed.
        """

        def _note() -> dict[str, Any]:
            from teatree.core.issue_hygiene import record_issue_note

            outcome = record_issue_note(
                host=_forge_client(service),
                issue_url=issue_url,
                purpose=purpose,
                content=body,
                sweep_run_id=sweep_run_id,
            )
            return {"issue_url": outcome.issue_url, "outcome": outcome.kind, "purpose": outcome.purpose.value}

        return await _run_hygiene_write(_note)

    async def issue_close(
        issue_url: str, *, rationale: str, reason: Literal["completed", "not_planned"], sweep_run_id: str = ""
    ) -> dict[str, Any]:
        """Close an issue via the hygiene facade: the rationale lands in the description, never a comment.

        *reason* is the forge's close reason: ``completed`` is refused unless a delivered ticket or
        a merged closing pull request covers the issue, ``not_planned`` closes without one. A backlog
        sweep passes its own open *sweep_run_id*, which counts the close.

        Routes through :func:`teatree.core.issue_hygiene.close_with_rationale` —
        the same self-author guard, leak scrub and audit every other write
        in this module gets, so this can no longer be the raw untyped-comment
        seam ``close_issue(comment=...)`` was. There is no untyped body-replace tool; use the
        sibling ``*_issue_note`` instead.
        """

        def _close() -> dict[str, Any]:
            from teatree.core.issue_hygiene import IssueClose, close_with_rationale

            outcome = close_with_rationale(
                host=_forge_client(service),
                issue_url=issue_url,
                close=IssueClose(rationale, IssueCloseReason(reason), action=f"{prefix}_issue_close"),
                sweep_run_id=sweep_run_id,
            )
            return {"issue_url": outcome.issue_url, "outcome": outcome.kind}

        return await _run_hygiene_write(_close)

    async def issue_labels(
        issue_url: str, *, add: list[str] | None = None, remove: list[str] | None = None
    ) -> dict[str, Any]:
        """Add and remove labels on an issue; only the owner's / factory bot's own issues may be changed.

        Adding a standing start label or removing ``needs-triage`` is refused: a person decides what the factory takes.
        """

        def _label() -> dict[str, Any]:
            from teatree.core.issue_hygiene import label_own_issue

            edited = label_own_issue(
                host=_forge_client(service),
                issue_url=issue_url,
                action=f"{prefix}_issue_labels",
                add=add or (),
                remove=remove or (),
            )
            return {"issue_url": issue_url, "labels": edited.get("labels", [])}

        return await _run_hygiene_write(_label)

    server.add_tool(issue_create, name=f"{prefix}_issue_create", annotations=_WRITE)
    server.add_tool(issue_note, name=f"{prefix}_issue_note", annotations=_WRITE)
    server.add_tool(issue_close, name=f"{prefix}_issue_close", annotations=_DESTRUCTIVE)
    server.add_tool(issue_labels, name=f"{prefix}_issue_labels", annotations=_WRITE)


class _PullRequestChecks(TypedDict):
    status: str
    failing_checks: list[str]


def _pr_checks(service: Service, repo: str, pr_iid: int) -> _PullRequestChecks:
    ref = PrRef(slug=repo, pr_id=pr_iid, host_kind=service.value)
    status, failing = CodeHostQuery(ref=ref, backend=_project_client(service, repo)).required_checks()
    return _PullRequestChecks(status=status, failing_checks=sorted(failing))


def _register_pr_reads(server: MCPServer, service: Service, prefix: str) -> None:
    def pr_list(repo: str, *, state: str = "", author: str = "") -> list[dict[str, Any]]:
        """PRs/MRs on *repo*, filtered by state (open/closed/merged) and author."""
        return _project_client(service, repo).list_prs(repo=repo, state=state, author=author)

    def pr_diff(repo: str, pr_iid: int) -> list[dict[str, Any]]:
        """The PR's changed files with per-file diffs."""
        return _project_client(service, repo).get_pr_diff(repo=repo, pr_iid=pr_iid)

    def pr_checks(repo: str, pr_iid: int) -> _PullRequestChecks:
        """Current required-check status of a PR/MR. GitHub also names the failing checks."""
        return _pr_checks(service, repo, pr_iid)

    def pr_commits(repo: str, pr_iid: int) -> list[dict[str, Any]]:
        """The commits on the PR."""
        return _project_client(service, repo).list_pr_commits(repo=repo, pr_iid=pr_iid)

    def repo_get(repo: str) -> dict[str, Any]:
        """*repo* metadata (default branch, path, id)."""
        return _forge_client(service).get_repo(repo=repo)

    for read in (pr_list, pr_diff, pr_checks, pr_commits, repo_get):
        register_read(server, service, prefix, read)


def _register_search_reads(server: MCPServer, service: Service, prefix: str) -> None:
    def issue_search(repo: str, query: str) -> dict[str, Any]:
        """Open issues in *repo* matching *query* (dup-check).

        Up to 10 summaries with number, title, url, state, updated_at; truncated
        is true when more match, so narrow the query.
        """
        scope = ForgeReadScope.of(service.value, current_caller())
        found = _project_client(service, repo).search_open_issues(repo=repo, query=query)
        matches = [issue for issue in found if scope.readable(issue)]
        return {
            "issues": [
                {
                    "number": issue.get("iid"),
                    "title": issue.get("title"),
                    "url": issue.get("web_url"),
                    "state": issue.get("state"),
                    "updated_at": issue.get("updated_at"),
                }
                for issue in matches[:_ISSUE_SEARCH_LIMIT]
            ],
            "truncated": len(matches) > _ISSUE_SEARCH_LIMIT,
        }

    def issue_list_assigned(assignee: str) -> list[dict[str, Any]]:
        """Open issues assigned to *assignee*."""
        return _assigned_issues(service, assignee)

    def my_merged_prs(author: str, *, updated_after: str = "") -> list[dict[str, Any]]:
        """Merged PRs/MRs authored by *author* (sweeps)."""
        return _forge_client(service).list_my_merged_prs(author=author, updated_after=updated_after or None)

    def pr_get(repo: str, pr_iid: int, pr_url: str) -> dict[str, Any]:
        """One PR's open/merge/draft state, author, and approval snapshot in a single read."""
        return _pr_snapshot(service, repo=repo, pr_iid=pr_iid, pr_url=pr_url)

    for read in (issue_search, pr_get):
        register_read(server, service, prefix, read)
    for listing in (issue_list_assigned, my_merged_prs):
        register_read(server, service, prefix, listing, spans_repositories=True)


def _update_target(service: Service, pr_url: str) -> str:
    ref = pr_ref_from_url(pr_url)
    if (
        ref
        and ref.host_kind == service.value
        and ref.host
        and FORGE_PATH.fullmatch(ref.slug)
        and not has_dot_segment(ref.slug)
    ):
        return pr_url.rstrip("/")
    msg = f"Expected a merge or pull request URL on the configured {service.value} forge"
    raise ToolError(msg)


def register_pr_update(server: MCPServer, service: Service) -> None:
    async def pr_update(
        pr_url: str, *, title: str | None = None, body: str | None = None, closes: list[str] | None = None
    ) -> str:
        """Update one MR title or body through the publish command. For a body, closes lists the refs it may close."""
        if (title is None) == (body is None) or (title is not None and closes):
            msg = "Supply either a title or a body. Only a body accepts closing references."
            raise ToolError(msg)

        def publish() -> str:
            target = _update_target(service, pr_url)
            if body is None:
                return str(run_command("publish", "pr-title", target, f"--title={title}"))
            with NamedTemporaryFile(mode="w", encoding="utf-8") as source:
                source.write(body)
                source.flush()
                flags = [f"--closes={ref}" for ref in closes or ()]
                return str(run_command("publish", "pr-body", target, "--body-file", source.name, *flags))

        return await sync_to_async(publish, thread_sensitive=True)()

    server.add_tool(pr_update, name=f"{service.value}_pr_update", annotations=_WRITE)


def register_github(server: MCPServer) -> None:
    _register(server, Service.GITHUB, "github")
    register_pr_update(server, Service.GITHUB)


def register_gitlab(server: MCPServer) -> None:
    _register(server, Service.GITLAB, "gitlab")
    register_pr_update(server, Service.GITLAB)
