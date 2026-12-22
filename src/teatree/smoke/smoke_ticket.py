"""The factory smoke ticket: the one text `t3 teatree smoke start` files and the follow-up reads back.

Every check names the capability it exercises and the one object it may touch, and reports counts and
states only, and the run touches the factory's own objects and the test environment. The
description and the rubric's expected entries are both built from :data:`CHECKS`.
"""

import logging
import re
from dataclasses import dataclass
from datetime import date
from typing import Self

from django.core.management.base import CommandError

from teatree.agents.sdk_tool_map import held_when_text
from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.intake.forge_payload import web_url_of
from teatree.core.intake.label_admission import payload_labels
from teatree.core.issue_writes.issue_origin import may_open_an_issue
from teatree.core.notify_targets import admin_card_channel
from teatree.core.overlay import OverlayConfig
from teatree.core.overlay_loader import get_overlay
from teatree.core.review.code_review_wording import CODE_REVIEW, SMOKE_CHECK_ID
from teatree.core.send_proxy import route_forge_write
from teatree.forge_writes.limits import WriteLimits
from teatree.seam_default import overlay_settings as shipped
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.seam_default.registry import how_to_set_in_factory_entry
from teatree.seam_default.repos import declared_repos
from teatree.smoke import smoke_rubric
from teatree.smoke.connector_probes import CONNECTORS
from teatree.smoke.slack_user_read import SET_THE_MESSAGE
from teatree.smoke.smoke_check import FILLED_AFTER_THE_MERGE, REPORT_ROW_RULE, Check
from teatree.smoke.smoke_effect_checks import EFFECT_CHECKS
from teatree.smoke.smoke_mailbox_checks import MAILBOX_CHECKS, mailbox_peer
from teatree.smoke.smoke_run_pod_checks import SLOT_CHECKS
from teatree.smoke.smoke_scenario_checks import SCENARIO_CHECKS
from teatree.smoke.smoke_worker_checks import LIVE_TASK_SETTING, WORKER_RUN_CHECKS
from teatree.ticket_intake.factory_instance import FactoryInstance
from teatree.types import RawAPIDict
from teatree.utils.forge import normalize_forge
from teatree.visibility import SMOKE_LABEL, stealth

logger = logging.getLogger(__name__)

TITLE = "Factory smoke test"
MARKER = "factory-smoke-run:"
PHASES = ("planning", "coding", "testing", "reviewing", "shipping")
SIGN_IN_PAGE_SETTING = "smoke_sign_in_page"
_UNSET = {
    "notion_page": (
        "none is named: record this entry as blocked, evidence 'no page named', fix 'share a page with the "
        f"integration, then {how_to_set_in_factory_entry('smoke_notion_page', '<page id>')}'"
    ),
    "notion_sandbox_page": (
        "none is set: record this entry as blocked, evidence 'no sandbox page', fix 'create a page, share it "
        f"with the integration, then {how_to_set_in_factory_entry('smoke_notion_sandbox_page', '<page id>')}'"
    ),
    "admin_channel": (
        "none is set: record this entry as blocked, evidence 'no admin channel configured', fix 'run "
        "t3 teatree config_setting set admin_card_channel <quoted channel id>'"
    ),
    "slack_user_read_message": (
        f"none is named: record this entry as blocked, evidence 'no message named', fix '{SET_THE_MESSAGE}'"
    ),
    "sentry_project": "none is named: use the first project listed",
    "sign_in_page": (
        "none is named: record this entry as blocked, evidence 'no sign-in page named', fix "
        f"'{how_to_set_in_factory_entry(SIGN_IN_PAGE_SETTING, '<sign-in page URL of the test environment>')}'"
    ),
}
_REFUSAL_RULE = " ".join(
    f"A failed {connector.key}-{smoke_rubric.PROBE_ROWS['write-back']} row may carry the refusal text verbatim "
    "on one line."
    for connector in CONNECTORS
)
_LATER = "a person can store this token, but nothing reads it yet"
_GITLAB_LATER = f"{_LATER}; the forge writer's personal fallback reads a separate secret an admin sets"
_READ_LATER = (
    "a person can store this token and the factory reads it for them, but a smoke run is nobody's and holds none"
)
_MAIL_LATER = (
    "a person connects Microsoft and the factory reads their own mail and calendar, but a smoke run is nobody's"
)


@dataclass(frozen=True, slots=True)
class Places:
    """The objects the steps may touch, named by the overlay; an unset one is reported, never guessed."""

    log_channel: str
    admin_channel: str
    slack_user_read_message: str
    notion_page: str
    notion_sandbox_page: str
    sentry_project: str
    smoke_live_task: str = ""
    sign_in_page: str = ""

    @classmethod
    def of(cls, config: OverlayConfig) -> Self:
        return cls(
            log_channel=WriteLimits.of(config).log_destination,
            admin_channel=admin_card_channel(),
            slack_user_read_message=str(
                getattr(config, "smoke_slack_user_read_message", shipped.SMOKE_SLACK_USER_READ_MESSAGE)
            ),
            notion_page=str(getattr(config, "smoke_notion_page", shipped.SMOKE_NOTION_PAGE)),
            notion_sandbox_page=str(getattr(config, "smoke_notion_sandbox_page", shipped.SMOKE_NOTION_SANDBOX_PAGE)),
            sentry_project=str(getattr(config, "smoke_sentry_project", shipped.SMOKE_SENTRY_PROJECT)),
            smoke_live_task=str(getattr(config, LIVE_TASK_SETTING, shipped.SMOKE_LIVE_TASK)),
            sign_in_page=str(getattr(config, SIGN_IN_PAGE_SETTING, shipped.SMOKE_SIGN_IN_PAGE)),
        )

    @classmethod
    def current(cls) -> Self:
        return cls.of(get_overlay(FACTORY_OVERLAY).config)


def _phase(phase: str) -> Check:
    return Check(
        f"phase-{phase}",
        phase,
        f"Compare the tools the {phase} run had (read from its recorded task attempt) with the tools "
        f"`tools_for_phase` in core/modelkit/phase_tools.py allows that phase. A capability is present when the "
        f"run had one of its tools ({held_when_text()}); one with no tool of its own is not compared. "
        "A missing capability is failed.",
        f"The recorded {phase} attempt.",
        "the tools compared and any that is missing",
    )


def _integration_checks() -> tuple[Check, ...]:
    evidence = "the exit code or status of each call and the names of any fields that differ, never a value"
    return tuple(
        check
        for connector in CONNECTORS
        for check in (
            Check(
                f"{connector.key}-{smoke_rubric.PROBE_ROWS['read']}",
                connector.key,
                f"Run the read probe of the {connector.label} connector on its test stage.",
                "The one value the probe names.",
                evidence,
                after_merge=True,
            ),
            Check(
                f"{connector.key}-{smoke_rubric.PROBE_ROWS['write-back']}",
                connector.key,
                "Run its write-back probe: read one value, write the same value back, read it again.",
                "The one value the probe names.",
                evidence,
                after_merge=True,
            ),
        )
    )


CHECKS: tuple[Check, ...] = (
    Check(
        "git",
        "git",
        "Create the worktree of this ticket, at the factory's own worktree path, and work in it.",
        "The worktree of this issue.",
        "the worktree path and the commit id",
    ),
    Check(
        "gitlab-read",
        "gitlab",
        "Read this issue and its labels from the code host.",
        "This issue only.",
        "the label names",
    ),
    Check(
        "gitlab-comment",
        "gitlab",
        "Post one note on this issue, then add the label nit to it and remove it again.",
        "This issue only.",
        "the note link",
    ),
    Check(
        SMOKE_CHECK_ID,
        "review",
        f"Run the {CODE_REVIEW} of the change and record its verdict before the merge request is opened.",
        "The change of this issue.",
        "the verdict and whether it was recorded before the merge request opened",
        after_merge_request=True,
    ),
    Check(
        "gitlab-merge-request",
        "gitlab",
        "Push the branch with `t3 push` (the worker publishes it), then open the merge request with the pr_create "
        f"tool, ready and not draft, only after the {CODE_REVIEW} verdict is recorded. "
        f"Its one change is {smoke_rubric.PATH}.",
        "The merge request of this issue.",
        "the merge request link and the names of any forge token variables in the run's environment, never a value",
        after_merge_request=True,
        after_merge=True,
    ),
    Check(
        "ci",
        "ci",
        "The head pipeline of that merge request runs on its own: start no job.",
        "That pipeline.",
        "the pipeline state and its link",
        after_merge_request=True,
        after_merge=True,
    ),
    Check(
        "merge",
        "gitlab",
        "Request the merge the normal way: once the head is approved under an admin's account, the merge happens "
        "through the normal merge path.",
        "The merge request of this issue.",
        "the merged state and the merge commit id",
        after_merge_request=True,
        after_merge=True,
    ),
    Check(
        "issue-closed",
        "gitlab",
        "Once the merge request is merged this issue is closed, by the merge or by the follow-up's close.",
        "This issue only.",
        "the issue state",
        after_merge_request=True,
        after_merge=True,
    ),
    Check(
        "slack-read",
        "slack",
        "Call slack_channel_history for the channel {log_channel}. Never post there.",
        "The factory's own log channel.",
        "the number of messages, never their text",
    ),
    Check(
        "slack-read-user-token",
        "slack user token",
        "Read one message by channel and timestamp, and its thread replies, through the factory's user-token read "
        "route: {slack_user_read_message}. The bot token alone cannot read it; an absent user token on the worker "
        "is blocked, not failed.",
        "The one message the ticket names.",
        "the author id, the timestamp and the length of the text, never the text or a token",
        after_merge=True,
    ),
    Check(
        "slack-write",
        "slack",
        "Post one message in the admin channel {admin_channel} and react to that message. Never use any other channel.",
        "The message this run posted.",
        "the message time and the reaction",
    ),
    Check(
        "notion-read",
        "notion",
        "Call notion_page_status for the page {notion_page}. Never write there.",
        "That one page.",
        "the page status, never its text",
    ),
    Check(
        "notion-write",
        "notion",
        "Write one line on the page {notion_sandbox_page}. Never write on any other page.",
        "That sandbox page.",
        "the line that was written, by its length",
    ),
    Check(
        "sentry",
        "sentry",
        "Call sentry_projects, then sentry_top_issues for the project {sentry_project}.",
        "That one project.",
        "the number of projects and of issues, never an issue title",
    ),
    Check(
        "sharepoint",
        "sharepoint",
        "Call sharepoint_list for the configured library root, then sharepoint_verify_read_only. Never read a file.",
        "The listing of the library root.",
        "the number of entries and the read-only verdict",
    ),
    *_integration_checks(),
    Check(
        "model",
        "model",
        "Run `t3 teatree box probe` and read its model row: the route this run used.",
        "The probe's model row.",
        "the route name",
        worker_verbs=("box probe",),
    ),
    Check(
        "secrets",
        "secrets",
        "Run `t3 teatree box probe` and read its secrets and secret-cache rows. A slot cannot read the store itself.",
        "The probe's secrets and secret-cache rows.",
        "the number of secrets and which are not cached, by name only, never a value",
        worker_verbs=("box probe",),
    ),
    *(_phase(phase) for phase in PHASES),
    Check(
        "identity",
        "forge identity",
        "Read back who authored this run's note, merge request and commit, and the state of the writer's probe row.",
        "The objects this run made.",
        "the role of each author (bot or person) and the writer state, never a token",
        after_merge_request=True,
    ),
    Check(
        "host-readings",
        "disk and memory",
        "Read the host readings the admission decision uses: free disk of the data and workspace paths, memory, "
        "load and core count. A reading that is unmeasured is failed.",
        "The readings only.",
        "each reading as measured or unmeasured, with its number",
    ),
    Check(
        "admin-card",
        "admin card",
        "Send one test card to the admin card channel and read back where it landed.",
        "The card this run posted.",
        "the channel kind and the message time, or the refusal reason",
    ),
    *SLOT_CHECKS,
    Check(
        "phase-skills",
        "skills",
        "For each phase, compare the skills the run loaded (its recorded receipts) "
        "with the skills that phase requires.",
        "The recorded attempts.",
        "the skills compared and any that is missing",
    ),
    Check(
        "forge-read-other",
        "gitlab",
        "List the open issues of each intake project and read one file of one companion repository through the worker.",
        "The listings and that one file.",
        "the number of projects read and of issues, and the file's size",
        worker_verbs=("forge_read", "config_setting get"),
    ),
    Check(
        "ticket-file",
        "filing",
        "File one issue through the factory's own filing tool from inside the run, then close it.",
        "A new issue made by this run and closed at once.",
        "the issue link and its closed state",
    ),
    Check(
        "slack-edit",
        "slack",
        "Edit the message this run posted, then delete it.",
        "The message this run posted.",
        "the edited and deleted states",
    ),
    *MAILBOX_CHECKS,
    *WORKER_RUN_CHECKS,
    *SCENARIO_CHECKS,
    *EFFECT_CHECKS,
    Check("mail", "mail", "A user's own mail connector.", "None yet.", "none", later=_MAIL_LATER),
    Check("slack-personal", "slack", "A user's own Slack connector.", "None yet.", "none", later=_READ_LATER),
    Check("gitlab-personal", "gitlab", "A user's own GitLab connector.", "None yet.", "none", later=_GITLAB_LATER),
    Check("notion-personal", "notion", "A user's own Notion connector.", "None yet.", "none", later=_READ_LATER),
)
CHECK_IDS = tuple(check.id for check in CHECKS)
#: The checks of functions not built yet: the ticket marks them, and one that does not work is no fault.
TARGET_IDS = frozenset(check.id for check in CHECKS if check.later)
BUILT_OR_TARGET_RULE = (
    "Each check is marked Built, a function meant to work today, or Target, one not built yet: only a Built check "
    "that does not work is a fault."
)


@dataclass(frozen=True, slots=True)
class SmokeTicket:
    title: str
    description: str
    labels: list[str]


def run_of(text: str) -> str:
    """The run id the marker line of an issue body names, or ``""``."""
    found = re.search(rf"^{re.escape(MARKER)} (\S+)", text, re.MULTILINE)
    return found[1] if found else ""


def run_prefix(target: str) -> str:
    return f"smoke-{target}-"


def run_id(target: str, today: date) -> str:
    return f"{run_prefix(target)}{today:%Y%m%d}"


def _checks_text(places: Places) -> str:
    named = {
        field: getattr(places, field) or _UNSET.get(field, "")
        for field in (
            "log_channel",
            "admin_channel",
            "slack_user_read_message",
            "notion_page",
            "notion_sandbox_page",
            "sentry_project",
            "sign_in_page",
        )
    }
    named["send_peer"] = mailbox_peer(places.smoke_live_task)
    return "\n".join(
        f"{number}. [{check.id}] "
        + (
            f"Target, not built yet: {check.later}. Record it as {smoke_rubric.NOT_TESTABLE}."
            if check.later
            else f"Built. {check.act.format(**named)}"
        )
        + (f" {FILLED_AFTER_THE_MERGE}" if check.after_merge else "")
        + f"\n   Safe object: {check.safe_object}\n   Evidence: {check.evidence}.{check.marks}"
        for number, check in enumerate(CHECKS, 1)
    )


def smoke_ticket(run: str, target: str, places: Places | None = None) -> SmokeTicket:
    columns = " | ".join(smoke_rubric.COLUMNS)
    description = (
        f"{MARKER} {run}\n\n"
        "This is the factory smoke test: a real run of the normal workflow, to prove every connector and every "
        "phase has what it needs. It touches the factory's own objects and the test environment. "
        f"Follow the workflow to the end: plan, code, test, {CODE_REVIEW}, then open the merge request, "
        "ready and not draft, "
        "including the merge and the closing of this issue. After a failed check, carry on with the next one. "
        f"{BUILT_OR_TARGET_RULE} {REPORT_ROW_RULE}\n\n"
        f"{_checks_text(places or Places.current())}\n\n"
        f"The one change of the merge request is {smoke_rubric.PATH}, rewritten whole. It starts with the lines "
        f"`- Run: {run}`, `- Date:`, `- Image:` and `- Instance: {target}`, then one table, {columns}, "
        f"with one row per check id above. Result is exactly one of {', '.join(smoke_rubric.RESULTS)}. "
        "Evidence is one line of counts and states: never the text of a message, issue, page or file, "
        f"and never a secret value. {smoke_rubric.WORDING_RULE} {_REFUSAL_RULE} "
        "How to fix is one line for every row that is not worked: the exact command to run, "
        "or the exact change needed."
    )
    return SmokeTicket(f"{TITLE}: {run}", description, [FactoryInstance.label_of(target), SMOKE_LABEL])


def open_runs(host: CodeHostBackend) -> list[RawAPIDict]:
    return [
        issue
        for issue in host.search_open_issues(repo=declared_repos().factory_project, query=MARKER)
        if SMOKE_LABEL in payload_labels(issue)
    ]


def unfiled_reason(repo: str = "") -> str:
    """Why an issue filed in *repo*, the factory's own by default, would not be now, or ``""`` when it would."""
    if stealth(repo or declared_repos().factory_project):
        return "stealth files the smoke's issues only where the forge shows them to the instance's person alone"
    if not may_open_an_issue():
        return "nobody asked for it, and this deployment opens no issue on its own"
    return ""


def file_issue(host: CodeHostBackend, title: str, description: str, labels: list[str]) -> str:
    """File one issue in the factory's own repo through the send proxy and return its link; a refusal raises.

    An issue nobody asked for, where the deployment opens none on its own, or one stealth keeps from a repository the
    forge does not show to the instance's person alone, is not filed: the link is empty, and :func:`unfiled_reason`
    says why.
    """
    repo = declared_repos().factory_project
    if reason := unfiled_reason(repo):
        logger.info("smoke: %r is not filed: %s", title, reason)
        return ""
    if not (forge := normalize_forge(str(getattr(host, "forge", "")))):
        msg = "the code host names no forge, so the issue has no destination to check"
        raise CommandError(msg)
    try:
        clean_title, clean_body = (
            route_forge_write(forge=forge, repo=repo, text=text, action="smoke_ticket", target=repo)
            for text in (title, description)
        )
        created = host.create_issue(repo=repo, title=clean_title, body=clean_body, labels=labels)
    except Exception as exc:  # a refused write and every transport failure end the command alike
        msg = f"the issue was not filed: {exc}"
        raise CommandError(msg) from exc
    if not (url := web_url_of(created)):
        msg = "the forge accepted the issue but returned no link for it"
        raise CommandError(msg)
    return url
