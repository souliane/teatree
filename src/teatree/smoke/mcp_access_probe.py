"""The MCP access row: two tools through the server's own access check, as a colleague and an admin.

An admin reads the ticket's issue; a colleague reads it only where the declared repositories say colleagues may, which
the factory's own repository, where a smoke ticket lies, does not.

Outside ``company`` the row also asks that the owner, whom a stdio server may be launched as, is a registered person.
"""

import logging
from collections.abc import Mapping, Sequence
from typing import Any, Final, Protocol

from asgiref.sync import async_to_sync
from django.utils.module_loading import import_string

from teatree.config.repos_row import readable_declared_row
from teatree.deployment_mode import is_company
from teatree.mcp.access import LOCAL_ADMIN, LOCAL_COLLEAGUE, Caller, acting_as
from teatree.smoke.smoke_rubric import BLOCKED, FAILED, WORKED, ProbeResult
from teatree.smoke.worker_probes import RunContext
from teatree.user_secrets.personal_access import operator_of, owner_key
from teatree.utils.url_slug import project_slug_from_ref

logger = logging.getLogger(__name__)

ISSUE_TOOL: Final = "gitlab_issue"
ADMIN_TOOL: Final = "review_request_check"
ALLOWED: Final = "allowed"
REFUSED: Final = "refused"
_TOOLS: Final = (ISSUE_TOOL, ADMIN_TOOL)
#: How each check says no, before the tool body runs: the access table by the tool's name, then the read's own check.
_REFUSALS: Final = tuple(f"{word} refused:" for word in (*_TOOLS, "forge read"))
_ROLE_NAMES: Final = {LOCAL_COLLEAGUE: "colleague", LOCAL_ADMIN: "admin"}
_FIX: Final = (
    "Read the MCP access table and the repos row: an admin reads the issue, a colleague only in a product repository, "
    "and only an admin checks the review channel."
)
_OWNER_FIX: Final = (
    "Keep one admin the registry names, set that row's user to the operator's own user, then run "
    "`t3 teatree operators invite <handle>`."
)


class _Named(Protocol):
    name: str


class _ToolServer(Protocol):
    async def list_tools(self) -> Sequence[_Named]: ...

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> object: ...


def _outcome(server: _ToolServer, tool: str, arguments: Mapping[str, str]) -> str:
    try:
        async_to_sync(server.call_tool)(tool, dict(arguments))
    except Exception as exc:  # the access check refuses in its own words; anything else came from the tool body
        if any(refusal in str(exc) for refusal in _REFUSALS):
            return REFUSED
        logger.info("smoke: %s passed the access check, then its body stopped", tool, exc_info=True)
        return f"stopped ({type(exc.__cause__ or exc).__name__})"
    return ALLOWED


def _expected(issue_url: str) -> Mapping[str, Mapping[Caller, str]]:
    project = project_slug_from_ref(issue_url)
    colleague_reads = ALLOWED if readable_declared_row().uses_product_workflow(project, "gitlab") else REFUSED
    return {
        ISSUE_TOOL: {LOCAL_COLLEAGUE: colleague_reads, LOCAL_ADMIN: ALLOWED},
        ADMIN_TOOL: {LOCAL_COLLEAGUE: REFUSED, LOCAL_ADMIN: ALLOWED},
    }


def mcp_access(context: RunContext) -> ProbeResult:
    merge_request = context.merge_request
    if merge_request is None:
        return ProbeResult(BLOCKED, "the run has no merge request to check the review channel for", "Open it.")
    server: _ToolServer = import_string("teatree.mcp.server.build_server")()
    listed = {tool.name for tool in async_to_sync(server.list_tools)()}
    if missing := sorted(set(_TOOLS) - listed):
        return ProbeResult(BLOCKED, f"not on the MCP server: {', '.join(missing)}", "Declare the gitlab service.")
    arguments = {ISSUE_TOOL: {"issue_url": context.ticket.issue_url}, ADMIN_TOOL: {"mr_url": merge_request.url}}
    answers: dict[Caller, dict[str, str]] = {}
    for caller in _ROLE_NAMES:
        with acting_as(caller):
            answers[caller] = {tool: _outcome(server, tool, arguments[tool]) for tool in _TOOLS}
    evidence = "; ".join(
        f"{_ROLE_NAMES[caller]}: " + ", ".join(f"{tool} {outcome}" for tool, outcome in by_tool.items())
        for caller, by_tool in answers.items()
    )
    expectations = _expected(context.ticket.issue_url)
    cells = [(expected, answers[caller][tool]) for tool, by in expectations.items() for caller, expected in by.items()]
    if any(REFUSED in {outcome, expected} for expected, outcome in cells if outcome != expected):
        return ProbeResult(FAILED, evidence, _FIX)
    if any(outcome != expected for expected, outcome in cells):
        return ProbeResult(BLOCKED, evidence, "Read the worker log: a tool passed the access check, then stopped.")
    return _with_the_owner(evidence)


def _with_the_owner(evidence: str) -> ProbeResult:
    # Asked of the registry: the worker that runs this row never carries the setting.
    if is_company():
        return ProbeResult(WORKED, evidence)
    if operator_of(owner_key()) is None:
        return ProbeResult(BLOCKED, f"{evidence}; stdio owner: not registered", _OWNER_FIX)
    return ProbeResult(WORKED, f"{evidence}; stdio owner: registered")
