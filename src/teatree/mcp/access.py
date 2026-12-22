"""Who may call which tool on the teatree MCP server: the caller, the tool classes and the one access table.

The transport names the caller; a tool argument never does. An admin passes every check. A run uses a tool on its own
ticket, task, pull request or question, and an admin's tool that names none of them only where the table serves it.
"""

import enum
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Any, Final, Protocol

from teatree.config import get_effective_settings
from teatree.core.answering.card_authority import NOT_YOURS, asked_for_by, card_answer_refusal
from teatree.core.coordinator_turn import is_resident_coordinator
from teatree.core.gates.run_step_gate import StepName, run_step_refusal
from teatree.core.invocation_cwd import from_here
from teatree.core.issue_writes.issue_origin import caller_request, task_request
from teatree.core.mcp_registration import StdioLaunch
from teatree.core.mcp_tool_group import Subject, SubjectKind, ToolAccess, ToolClass
from teatree.core.modelkit.phase_tools import OWN_MESSAGE_WRITES
from teatree.core.models import DeferredQuestion, MergeClear, PullRequest, Task, Ticket
from teatree.core.models.question_actions import delegated_refusal, is_action_question
from teatree.core.models.question_subject import subject_ticket
from teatree.core.notify_targets import resolve_user_id
from teatree.core.overlay_loader import get_all_overlays
from teatree.deployment_mode import is_company
from teatree.mcp.run_scope import RunOwn, ticket_references
from teatree.types import AskerLevel
from teatree.utils.url_slug import issue_url_forms


class CallerKind(enum.StrEnum):
    PERSON = "person"
    RUN = "run"


@dataclass(frozen=True)
class Caller:
    key: str
    role: AskerLevel
    kind: CallerKind
    source: str
    own: RunOwn | None = None
    over_network: bool = False
    #: Tools this run may also use on a ticket, task, issue or question that is not its own.
    tools_beyond_own: frozenset[str] = frozenset()
    #: Built from the run bridge's own record of the run's grant, which no process of the run can change.
    bridged: bool = False

    @classmethod
    def person(cls, key: str, source: str, *, over_network: bool = False) -> "Caller":
        return cls(key, role_of(key), CallerKind.PERSON, source, over_network=over_network)

    @classmethod
    def signed_up(cls, key: str, source: str, *, over_network: bool = False) -> "Caller":
        """A person known only by the key they signed themselves up with: an admin while every caller is one."""
        role = AskerLevel.ADMIN if _every_caller_is_admin() else AskerLevel.COLLEAGUE
        return cls(key, role, CallerKind.PERSON, source, over_network=over_network)

    @property
    def recorded_as(self) -> str:
        """The name a record keeps: a person named over stdio carries the transport, which the key alone would hide."""
        return f"{self.key} over {LOCAL_SOURCE}" if self.source == LOCAL_SOURCE and self.key != LOCAL_KEY else self.key

    def request(self) -> str:
        """Who asked: a signed-in person, the owner a launcher names on stdio, a bridged run's admin, a command's."""
        if self.own is not None:
            # In ``personal`` only the coordinator its admin talks to asks; every other run waits on the setting.
            asks = self.bridged and (bool(self.tools_beyond_own) or is_company())
            task = Task.objects.filter(pk=self.own.task_id).first() if asks else None
            return task_request(task) if task is not None else ""
        if self.kind is not CallerKind.PERSON or not self.key:
            return ""
        if self.source == LOCAL_SOURCE and self.key == LOCAL_KEY:
            return caller_request()
        return self.key

    def remember_filed_issue(self, issue_url: str) -> None:
        """Let the run that filed *issue_url* close it later; a run's scope otherwise names only its own issue."""
        if self.own is None or not issue_url:
            return
        ticket = Task.objects.select_related("ticket").get(pk=self.own.task_id).ticket
        ticket.merge_extra(append_to_lists={FILED_ISSUES_KEY: [issue_url_forms(issue_url)[0]]})


#: What an admin's coordinating run reads and does on tickets other than its own.
COORDINATOR_TOOLS = frozenset(
    {
        "ticket_get",
        "pr_for_ticket",
        "task_list",
        "worktree_status",
        "github_pr_update",
        "gitlab_pr_update",
        "task_fail",
        "gitlab_issue_close",
        "pr_create",
        "question_answer",
        "question_reopen",
        "question_dismiss",
        "ticket_add_repos",
        "task_create",
        "ticket_transition",
        "config_setting_set",
        "pr_merge",
    }
)


NO_CALLER = Caller(key="", role=AskerLevel.UNKNOWN, kind=CallerKind.PERSON, source="unset")
LOCAL_SOURCE = "stdio"
LOCAL_KEY = "local"
LOCAL_ADMIN = Caller(key=LOCAL_KEY, role=AskerLevel.ADMIN, kind=CallerKind.PERSON, source=LOCAL_SOURCE)
LOCAL_COLLEAGUE = Caller(key=LOCAL_KEY, role=AskerLevel.COLLEAGUE, kind=CallerKind.PERSON, source=LOCAL_SOURCE)


def local_caller(launch: StdioLaunch) -> Caller:
    """The stdio caller: the owner only when the launch asks, its start allows it and an overlay names them."""
    from teatree.core.operator_auth.owner_launch import owner_of_this_launch

    if launch.colleague:
        return LOCAL_COLLEAGUE
    person = owner_of_this_launch() if launch.as_owner else ""
    return replace(LOCAL_ADMIN, key=person) if person else LOCAL_ADMIN


def run_caller(task_id: int | None, *, colleague: bool) -> Caller:
    """A caller bound to the run's own task and ticket, never the local session."""
    task = None if task_id is None else Task.objects.select_related("ticket").filter(pk=task_id).first()
    if task is None:
        return NO_CALLER
    own = RunOwn(task.pk, task.ticket.pk, frozenset(ticket_references(task.ticket)), task.phase)
    return Caller(
        f"task:{task.pk}", AskerLevel.COLLEAGUE, CallerKind.PERSON if colleague else CallerKind.RUN, "run grant", own
    )


FILED_ISSUES_KEY: Final = "run_filed_issues"


def _filed_by(own: RunOwn, issue_url: str) -> bool:
    task = Task.objects.select_related("ticket").filter(pk=own.task_id).first()
    extra = task.ticket.extra if task is not None and isinstance(task.ticket.extra, dict) else {}
    filed = extra.get(FILED_ISSUES_KEY)
    return isinstance(filed, list) and issue_url_forms(issue_url)[0] in filed


def bridged_run_caller(task_id: int | None, *, colleague: bool) -> Caller:
    """The run's own caller, plus :data:`COORDINATOR_TOOLS` while its task is a coordinating one an admin asked for."""
    caller = run_caller(task_id, colleague=colleague)
    if caller.own is None:
        return caller
    caller = replace(caller, bridged=True)
    if colleague:
        return caller
    task = Task.objects.select_related("ticket").get(pk=caller.own.task_id)
    return replace(caller, tools_beyond_own=COORDINATOR_TOOLS) if is_resident_coordinator(task) else caller


_current: ContextVar[Caller] = ContextVar("teatree_mcp_caller", default=NO_CALLER)


def current_caller() -> Caller:
    return _current.get()


def asked_by_signed_in_person() -> bool:
    """Whether the call being served is a person's own: signed in over the network, and bound to no run."""
    caller = current_caller()
    return caller.kind is CallerKind.PERSON and caller.own is None and bool(caller.key) and caller.over_network


@contextmanager
def acting_as(caller: Caller) -> Generator[Caller]:
    token = _current.set(caller)
    try:
        yield caller
    finally:
        _current.reset(token)


class _CallerRoleHook(Protocol):
    def __call__(self, key: str) -> AskerLevel: ...


def _every_caller_is_admin() -> bool:
    return get_effective_settings().mcp_every_caller_is_admin


def role_of(key: str) -> AskerLevel:
    """The registry's answer for *key*; while every caller is an admin, it raises anyone the registry still serves."""
    hooks = (overlay.mcp_caller_role for overlay in get_all_overlays().values())
    hook: _CallerRoleHook | None = next((hook for hook in hooks if hook is not None), None)
    level = AskerLevel.UNKNOWN if hook is None else hook(key)
    if (hook is None or level is not AskerLevel.UNKNOWN) and _every_caller_is_admin():
        return AskerLevel.ADMIN
    return level


def _ticket(ref: str) -> Ticket | None:
    try:
        return Ticket.objects.resolve(ref) if ref else None
    except Ticket.DoesNotExist:
        return None


def _task_ticket(ref: str) -> Ticket | None:
    task = Task.objects.select_related("ticket").filter(pk=int(ref)).first() if ref.isdigit() else None
    return None if task is None else task.ticket


def _question(ref: str) -> DeferredQuestion | None:
    return DeferredQuestion.objects.filter(pk=int(ref)).first() if ref.isdigit() else None


def _worktree_ticket(ref: str) -> Ticket | None:
    # An empty path would resolve against this server's own working directory; a check registers nothing.
    from teatree.core.intake.resolve import WorktreeNotFoundError, resolve_worktree

    if not ref:
        return None
    try:
        return resolve_worktree(from_here(ref), read_only=True).ticket
    except WorktreeNotFoundError:
        return None


def _issue_ticket(ref: str) -> Ticket | None:
    return Ticket.objects.filter(issue_url=ref).first() if ref else None


class _MergeWork:
    """The ticket behind what a merge names: a clearance or a pull request."""

    @staticmethod
    def of_clear(ref: str) -> Ticket | None:
        clear = MergeClear.objects.select_related("ticket").filter(pk=int(ref)).first() if ref.isdigit() else None
        return None if clear is None else clear.ticket

    @staticmethod
    def of_pull_request(ref: str) -> Ticket | None:
        row = PullRequest.objects.recorded_row(ref)
        return None if row is None else row.ticket


NOT_ON_THIS_RUN = "is not on this run"
_SENTENCE_TAILS = frozenset({NOT_YOURS, NOT_ON_THIS_RUN})

# A subject kind with no reader here is owned by admins only.
_SUBJECT_TICKETS: dict[SubjectKind, Callable[[str], Ticket | None]] = {
    SubjectKind.TICKET: _ticket,
    SubjectKind.TASK: _task_ticket,
    SubjectKind.WORKTREE: _worktree_ticket,
    SubjectKind.ISSUE: _issue_ticket,
    SubjectKind.MERGE_CLEAR: _MergeWork.of_clear,
    SubjectKind.PULL_REQUEST: _MergeWork.of_pull_request,
}


def ownership_refusal(caller: Caller, subject: Subject | None) -> str:
    """Why *caller* does not own *subject*, empty when it does: an admin owns everything, a run what its scope names."""
    if caller.role is AskerLevel.ADMIN:
        return ""
    if caller.kind is CallerKind.RUN or caller.own is not None:
        return "" if _runs_own(caller.own, subject) else NOT_ON_THIS_RUN
    if not caller.key or subject is None:
        return NOT_YOURS
    if subject.kind is SubjectKind.QUESTION:
        question = _question(subject.ref)
        if question is None:
            return NOT_YOURS
        return card_answer_refusal(question, caller.key, admin=False, owner_id=resolve_user_id())
    ticket_of = _SUBJECT_TICKETS.get(subject.kind)
    ticket = None if ticket_of is None else ticket_of(subject.ref)
    return "" if ticket is not None and asked_for_by(ticket, caller.key) else NOT_YOURS


def _runs_own(own: RunOwn | None, subject: Subject | None) -> bool:
    if subject is None:
        return True
    if own is None:
        return False
    if subject.kind is SubjectKind.TASK:
        return own.owns_task(subject.ref)
    if subject.kind is SubjectKind.QUESTION:
        question = _question(subject.ref)
        ticket = None if question is None else subject_ticket(question)
        return ticket is not None and own.is_ticket(ticket.pk)
    if (ticket_of := _SUBJECT_TICKETS.get(subject.kind)) is None:
        return False
    ticket = ticket_of(subject.ref)
    filed = subject.kind is SubjectKind.ISSUE and _filed_by(own, subject.ref)
    return filed or (ticket is not None and own.is_ticket(ticket.pk))


def _on_record(subject: Subject | None) -> bool:
    """Whether *subject* names a ticket, task, issue or question the factory holds."""
    if subject is None:
        return False
    if subject.kind is SubjectKind.QUESTION:
        return _question(subject.ref) is not None
    ticket_of = _SUBJECT_TICKETS.get(subject.kind)
    return ticket_of is not None and ticket_of(subject.ref) is not None


def _agent_answer_limit(subject: Subject | None) -> str:
    """The limit a card keeps on an agent's answer; any other owner question is left to the command's grant check."""
    if subject is None or subject.kind is not SubjectKind.QUESTION or (card := _question(subject.ref)) is None:
        return ""
    if is_action_question(card) or card.audience == DeferredQuestion.Audience.INTERNAL:
        return delegated_refusal(card) or ""
    return ""


def owns(caller: Caller, subject: Subject | None) -> bool:
    return not ownership_refusal(caller, subject)


_OFFERED_TO_A_COLLEAGUE = frozenset({ToolClass.READ_ANY, ToolClass.OWN_SCOPE, ToolClass.OWN_MESSAGE})


def _offered_to_a_colleague(caller: Caller, access: ToolAccess) -> bool:
    if access.tool_class not in _OFFERED_TO_A_COLLEAGUE:
        return False
    return not caller.over_network or access.tool_class is ToolClass.READ_ANY or access.colleague_over_network


def listed_to(caller: Caller, access: ToolAccess | None) -> bool:
    if access is None:
        return False
    if caller.kind is CallerKind.RUN or caller.role is AskerLevel.ADMIN:
        return True
    return caller.role is AskerLevel.COLLEAGUE and _offered_to_a_colleague(caller, access)


def caller_refusal(caller: Caller, tool: str, access: ToolAccess | None, arguments: Mapping[str, Any]) -> str:
    if access is None:
        return f"{tool} refused: it has no entry in the access table."
    if caller.role is AskerLevel.ADMIN:
        return ""
    if caller.kind is CallerKind.RUN:
        return _run_refusal(caller, tool, access, arguments)
    if caller.role is not AskerLevel.COLLEAGUE:
        return f"{tool} refused: {caller.key or 'this caller'} is not a registered person."
    return _colleague_refusal(caller, tool, access, arguments)


def _run_refusal(caller: Caller, tool: str, access: ToolAccess, arguments: Mapping[str, Any]) -> str:
    if access.closed_to_runs and tool not in caller.tools_beyond_own:
        served = "the admin's coordinator run" if tool in COORDINATOR_TOOLS else "an admin"
        return f"{tool} refused: only {served} may use it."
    phase, for_an_admin = caller.own.phase if caller.own else "", tool in caller.tools_beyond_own
    if why := run_step_refusal(access.step_of(arguments), phase=phase, for_an_admin=for_an_admin):
        return f"{tool} refused: {why}."
    subject = access.subject_of(arguments)
    if tool in caller.tools_beyond_own and _on_record(subject):
        return f"{tool} refused: {why}." if (why := _agent_answer_limit(subject)) else ""
    return _subject_refusal(caller, tool, access, arguments)


def _colleague_refusal(caller: Caller, tool: str, access: ToolAccess, arguments: Mapping[str, Any]) -> str:
    if access.tool_class not in _OFFERED_TO_A_COLLEAGUE:
        return f"{tool} refused: only an admin may use it."
    if not _offered_to_a_colleague(caller, access):
        return f"{tool} refused: only an admin may use it over HTTPS."
    if access.tool_class is ToolClass.READ_ANY and caller.own is None:
        return ""
    return _subject_refusal(caller, tool, access, arguments)


def _subject_refusal(caller: Caller, tool: str, access: ToolAccess, arguments: Mapping[str, Any]) -> str:
    if access.tool_class is ToolClass.OWN_MESSAGE:
        return ""
    subject = access.subject_of(arguments)
    if not (why := ownership_refusal(caller, subject)):
        return ""
    named = f"{subject.kind} {subject.ref or '(none given)'}" if subject else "its subject"
    return f"{tool} refused: {named}{' ' if why in _SENTENCE_TAILS else ': '}{why}."


_READ = ToolAccess(ToolClass.READ_ANY)
_ADMIN = ToolAccess(ToolClass.ADMIN_ONLY)
#: An admin's tool a run uses too: a read, or a write whose own gates judge what it says and where.
_ADMIN_OR_RUN = ToolAccess(ToolClass.ADMIN_ONLY, served_to_runs=True)
_ADMIN_OR_OWN_TICKET = ToolAccess(ToolClass.ADMIN_ONLY, SubjectKind.TICKET, "ticket")
_TICKET_READ = ToolAccess(ToolClass.READ_ANY, SubjectKind.TICKET, "ticket")
FORGES = ("github", "gitlab")
_FORGE_READS = (
    "current_user",
    "my_prs",
    "review_requested",
    "pr_author",
    "pr_comments",
    "issue",
    "issue_comments",
    "pr_list",
    "pr_diff",
    "pr_checks",
    "pr_commits",
    "repo_get",
    "issue_search",
    "issue_list_assigned",
    "my_merged_prs",
    "pr_get",
)
_ISSUE = ToolAccess(ToolClass.OWN_SCOPE, SubjectKind.ISSUE, "issue_url")
#: A write the tool makes on the caller's own account only, which every signed-in person may use, over HTTPS too.
OWN_ACCOUNT_WRITE = ToolAccess(ToolClass.OWN_MESSAGE, colleague_over_network=True)

TOOL_ACCESS: dict[str, ToolAccess] = {
    **dict.fromkeys(OWN_MESSAGE_WRITES, ToolAccess(ToolClass.OWN_MESSAGE, colleague_over_network=True)),
    **dict.fromkeys(
        (
            "command_search",
            "factory_figures",
            "gate_status",
            "loop_stats",
            "config_setting_get",
            "ticket_list",
            "ticket_search",
        ),
        _READ,
    ),
    **dict.fromkeys(("ticket_get", "pr_for_ticket", "task_list", "worktree_status"), _TICKET_READ),
    **{f"{forge}_{read}": _READ for forge in FORGES for read in _FORGE_READS},
    **{f"{forge}_issue_note": replace(_ISSUE, colleague_over_network=True) for forge in FORGES},
    **{f"{forge}_issue_close": _ISSUE for forge in FORGES},
    "pr_create": ToolAccess(ToolClass.OWN_SCOPE, SubjectKind.TICKET, "ticket", colleague_over_network=True),
    "ticket_add_repos": ToolAccess(ToolClass.ADMIN_ONLY, SubjectKind.TICKET, "ticket", coordinator_only=True),
    "task_fail": ToolAccess(ToolClass.OWN_SCOPE, SubjectKind.TASK, "task_id"),
    "question_answer": ToolAccess(
        ToolClass.OWN_SCOPE, SubjectKind.QUESTION, "question_id", colleague_over_network=True
    ),
    "question_reopen": ToolAccess(ToolClass.ADMIN_ONLY, SubjectKind.QUESTION, "question_id", coordinator_only=True),
    "question_dismiss": ToolAccess(ToolClass.ADMIN_ONLY, SubjectKind.QUESTION, "question_id", coordinator_only=True),
    "worktree_teardown": ToolAccess(ToolClass.OWN_SCOPE, SubjectKind.WORKTREE, "path"),
    "pr_merge": ToolAccess(ToolClass.BY_ARGUMENT, SubjectKind.MERGE_CLEAR, "clear_id"),
    "review_approve": OWN_ACCOUNT_WRITE,
    "question_inbox": _READ,
    **dict.fromkeys(("task_create", "record_e2e_run"), _ADMIN_OR_OWN_TICKET),
    "ticket_visit_phase": replace(_ADMIN_OR_OWN_TICKET, step_name=StepName.PHASE),
    "ticket_transition": replace(_ADMIN_OR_OWN_TICKET, argument="ticket_id", step_name=StepName.TRANSITION),
    "task_complete": ToolAccess(ToolClass.ADMIN_ONLY, SubjectKind.TASK, "task_id"),
    **{f"{forge}_pr_update": ToolAccess(ToolClass.ADMIN_ONLY, SubjectKind.PULL_REQUEST, "pr_url") for forge in FORGES},
    "config_setting_set": _ADMIN,
    **dict.fromkeys(
        (
            *(f"{forge}_issue_create" for forge in FORGES),
            "review_post_comment",
            "review_post_comments",
            "review_request_post",
            "slack_react",
            "notion_create",
            "notion_comment",
            "question_list",
            "factory_signals",
            "factory_score",
            "telemetry_rows",
            "incoming_event_recent",
            "forge_ingest_metrics",
            "ticket_start",
            "ticket_clear",
            "notify_user",
            "escalate",
            "coordinator_reply",
            "review_request_check",
            *(f"{forge}_issue_labels" for forge in FORGES),
            *(f"agent_mailbox_{verb}" for verb in ("self", "peers", "send", "inbox", "wait")),
            *(f"slack_{verb}" for verb in ("mentions", "channel_history", "thread_replies", "permalink")),
            *(
                f"notion_{verb}"
                for verb in ("page_status", "discussions", "query", "replace", "archive", "property_set")
            ),
            *(f"sentry_{verb}" for verb in ("top_issues", "issue_get", "issue_events", "issue_resolve", "projects")),
            *(f"sharepoint_{verb}" for verb in ("list", "cat", "verify_link", "verify_read_only")),
        ),
        _ADMIN_OR_RUN,
    ),
}

TOOL_ACCESS.update(
    {
        **dict.fromkeys(
            (
                "question_record",
                "grant_list",
                "notify_post",
                "pr_post_test_plan",
                "review_reply_to_discussion",
                "review_resolve_discussion",
            ),
            _ADMIN_OR_RUN,
        ),
    }
)
