"""Which factory identities intake lists assigned issues for, and which box of several takes a ticket by its label.

Core's intake (`IssueIntakeScanner._admits`) takes an issue only when the factory identities alone are assigned to it,
and the dispatch tick (`_global_dispatch_jobs`) runs the sync. The sync writes labels only, and none in stealth.
"""

import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import ClassVar
from urllib.parse import urlsplit

import httpx

from teatree.config.repos_row import RemoteRepository
from teatree.core.intake.label_admission import payload_labels
from teatree.core.models import ImplementedIssueMarker, Ticket
from teatree.core.overlay import OverlayConfig
from teatree.core.overlay_loader import get_overlay
from teatree.forge_client.gitlab_issues import GitLabIssues
from teatree.forge_writes.factory_bot_authored import bot_authors
from teatree.loop.scanners.base import ScannerError, ScannerErrorClass, ScanSignal
from teatree.ops.models.intake_refusal_notice import IntakeRefusalNotice, RefusalKind
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.seam_default.repos import declared_repos
from teatree.source_activity.actors import ForgeActors
from teatree.ticket_intake.factory_instance import FactoryInstance, box_markers, owns, unmarked_owner
from teatree.ticket_intake.intake_routing import HUMAN_ONLY_LABELS, foreign_loop_labels, human_only, route_repos
from teatree.types import RawAPIDict
from teatree.utils.git_remote import gitlab_remote
from teatree.utils.run import redact_secrets
from teatree.utils.url_slug import GitLabIssuePath
from teatree.visibility import LABEL_SCOPE, stealth

logger = logging.getLogger(__name__)

_WORKING_STATES = (
    Ticket.State.SCOPED,
    Ticket.State.WORK_STARTED,
    Ticket.State.PLAN_RECORDED,
    Ticket.State.CODED,
    Ticket.State.TESTED,
    Ticket.State.SELF_REVIEWED,
    Ticket.State.PR_OPENED,
    Ticket.State.REVIEW_REQUESTED,
)
_RELEASED_STATES = (Ticket.State.MERGED, Ticket.State.RETRO_RECORDED, Ticket.State.DELIVERED, Ticket.State.IGNORED)

type IssueKey = tuple[str, int]


def issue_key(url: str) -> IssueKey | None:
    if "?" in url or "#" in url:
        return None
    try:
        parsed = urlsplit(url.strip())
    except ValueError:
        return None
    if (
        parsed.scheme in {"http", "https"}
        and parsed.netloc == "gitlab.com"
        and (issue := GitLabIssuePath.parse(parsed.path))
    ):
        return issue.project.casefold(), int(issue.number)
    return None


def _issue_keys(urls: Iterable[str]) -> set[IssueKey]:
    return {key for url in urls if (key := issue_key(url))}


def _foreign_labels(instance: FactoryInstance, issue: RawAPIDict) -> list[str]:
    return sorted(box_markers(payload_labels(issue)) - {instance.label})


def factory_identities(url: str) -> frozenset[str]:
    return ForgeActors.for_url(url).factory


def factory_assignee_scope() -> tuple[tuple[str, ...], None]:
    """The identities a taken issue may be assigned to, and no repository scope: every project the token sees."""
    if not (factory_project := declared_repos().factory_project):
        return (), None
    return tuple(sorted(factory_identities(f"https://gitlab.com/{factory_project}"))), None


def undeclared_project(issue: RawAPIDict) -> str:
    """The project of *issue* when no declared repository or tracker is it, else ``""``; an unread link names none."""
    url = str(issue.get("web_url", "")).strip()
    if (repository := RemoteRepository.from_item_url(url)) is None:
        return url or "an issue with no link"
    declared = {path.casefold() for path in declared_repos().issue_project_paths}
    return repository.project if repository.project not in declared else ""


def intake_refusal(issue: RawAPIDict, overlay: str) -> str:
    if overlay != FACTORY_OVERLAY:
        return ""
    if project := undeclared_project(issue):
        return f"its project {project} has no declared repository, so it is skipped"
    labels = payload_labels(issue)
    if human_only(labels):
        return f"reserved for a human ({', '.join(HUMAN_ONLY_LABELS)})"
    config = get_overlay(FACTORY_OVERLAY).config
    if held := _held_elsewhere(FactoryInstance.of(config), issue):
        return held
    if foreign := foreign_loop_labels(labels, config):
        IntakeRefusalNotice.objects.note_issue(issue, RefusalKind.FOREIGN_LOOP_LABEL, foreign)
        return f"carries {', '.join(foreign)}, which belongs to another intake loop"
    return _unrouted(issue, labels)


def _unrouted(issue: RawAPIDict, labels: frozenset[str]) -> str:
    key = issue_key(str(issue.get("web_url", "")))
    trackers = declared_repos().trackers
    tracker = next((tracker for tracker in trackers if key and tracker.project_path == key[0]), None)
    if tracker and not route_repos(labels, tracker.routes):
        IntakeRefusalNotice.objects.note_issue(issue, RefusalKind.UNROUTED, ("",))
        return f"names no code repo (needs {' or '.join(label for label, _ in tracker.routes)})"
    return ""


def _held_elsewhere(instance: FactoryInstance, issue: RawAPIDict) -> str:
    if owns(issue):
        return ""
    if held := _foreign_labels(instance, issue):
        if not instance.valid:
            return (
                f"carries {', '.join(held)} but this box's factory_instance_name is {instance.name!r}, "
                "so it cannot tell whether the issue is its own"
            )
        return f"held by {', '.join(held)}"
    owner = unmarked_owner(get_overlay(FACTORY_OVERLAY).config)
    unmarked = f"carries no {LABEL_SCOPE} label, which factory_unmarked_owner gives to box {owner!r}"
    return f"{unmarked}, not {instance.name!r}"


def working_issue_keys() -> set[IssueKey]:
    tickets = Ticket.objects.filter(overlay=FACTORY_OVERLAY, role=Ticket.Role.AUTHOR, state__in=_WORKING_STATES)
    markers = ImplementedIssueMarker.objects.filter(overlay=FACTORY_OVERLAY)
    let_go = markers.filter(state__in=ImplementedIssueMarker.State.relinquished())
    live = markers.exclude(state__in=ImplementedIssueMarker.State.terminal())
    return (
        _issue_keys(tickets.values_list("issue_url", flat=True))
        - _issue_keys(let_go.values_list("issue_url", flat=True))
    ) | _issue_keys(live.values_list("issue_url", flat=True))


def released_issue_keys() -> set[IssueKey]:
    tickets = Ticket.objects.filter(overlay=FACTORY_OVERLAY, role=Ticket.Role.AUTHOR, state__in=_RELEASED_STATES)
    markers = ImplementedIssueMarker.objects.filter(
        overlay=FACTORY_OVERLAY, state__in=ImplementedIssueMarker.State.terminal()
    )
    return _issue_keys(tickets.values_list("issue_url", flat=True)) | _issue_keys(
        markers.values_list("issue_url", flat=True)
    )


@dataclass
class _Pass:
    instance: FactoryInstance
    signals: list[ScanSignal] = field(default_factory=list)
    added: int = 0
    removed: int = 0

    def sync(self, project: str, issues: GitLabIssues, working: set[int], released: set[int]) -> None:
        labelled = {
            issue["iid"]: issue
            for issue in issues.labelled(project, self.instance.label)
            if isinstance(issue.get("iid"), int)
        }
        for iid in sorted(working - labelled.keys()):
            self._add(project, issues, iid)
        for iid in sorted(labelled.keys() - working):
            if iid in released or labelled[iid].get("state") == "closed":
                self._release(project, issues, iid)

    def _release(self, project: str, issues: GitLabIssues, iid: int) -> None:
        updated = issues.update(project, iid, {"remove_labels": self.instance.label})
        self._confirm(project, iid, updated, present=False)
        self.removed += 1

    def _add(self, project: str, issues: GitLabIssues, iid: int) -> None:
        url = f"https://gitlab.com/{project}/-/issues/{iid}"
        try:
            issue = issues.get(project, iid)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != httpx.codes.NOT_FOUND:
                raise
            logger.warning("factory presence: GitLab has no %s, so %s skips it", url, self.instance.label)
            return
        if issue.get("state") == "closed":
            return
        if held := _foreign_labels(self.instance, issue):
            logger.warning("factory presence: %s is held by %s, so %s stays off it", url, held, self.instance.label)
            self.signals.append(
                ScanSignal(
                    kind="factory_presence.contested",
                    summary=f"{url}: held by {', '.join(held)}",
                    payload={"url": url},
                )
            )
            return
        self._confirm(project, iid, issues.update(project, iid, {"add_labels": self.instance.label}), present=True)
        self.added += 1

    def _confirm(self, project: str, iid: int, updated: RawAPIDict, *, present: bool) -> None:
        if (self.instance.label in payload_labels(updated)) == present:
            return
        url = f"https://gitlab.com/{project}/-/issues/{iid}"
        logger.warning("factory presence: GitLab did not confirm the write for %s on %s", self.instance.label, url)
        self.signals.append(
            ScanSignal(
                kind="factory_presence.unconfirmed",
                summary=f"{url}: write not confirmed",
                payload={"url": url},
            )
        )


@dataclass(slots=True)
class FactoryPresenceScanner:
    config: OverlayConfig | None = None
    client: httpx.Client | None = None
    colleague_action: ClassVar[str | None] = None
    name: str = "factory_presence"

    def scan(self) -> list[ScanSignal]:
        config = self.config or get_overlay(FACTORY_OVERLAY).config
        instance = FactoryInstance.of(config)
        if not instance.valid or stealth():
            return []
        working = working_issue_keys()
        released = released_issue_keys()
        tally = _Pass(instance)
        failures: list[str] = []
        transport_failures = 0
        for project in self._trusted_author_slugs(declared_repos().issue_project_paths):
            try:
                forge = GitLabIssues.presence(config, project, client=self.client)
            except ValueError as exc:
                failures.append(f"{project}: {exc}")
                continue
            try:
                tally.sync(project, forge, self._iids_in(working, project), self._iids_in(released, project))
            except httpx.HTTPError as exc:
                logger.warning("factory presence: syncing %s failed", project, exc_info=True)
                failures.append(f"{project}: {redact_secrets(str(exc))}")
                transport_failures += isinstance(exc, httpx.TransportError)
        logger.info(
            "factory presence %s: added=%d removed=%d flagged=%d failed=%d",
            instance.label,
            tally.added,
            tally.removed,
            len(tally.signals),
            len(failures),
        )
        if failures:
            only_transport = transport_failures == len(failures)
            error_class = ScannerErrorClass.NETWORK if only_transport else ScannerErrorClass.UNKNOWN
            raise ScannerError(scanner=self.name, error_class=error_class, detail="; ".join(failures))
        return tally.signals

    @staticmethod
    def _trusted_author_slugs(slugs: tuple[str, ...]) -> tuple[str, ...]:
        forge = get_overlay(FACTORY_OVERLAY).config.gitlab_url
        return tuple(slug for slug in slugs if bot_authors(gitlab_remote(slug), forge))

    @staticmethod
    def _iids_in(keys: set[IssueKey], project: str) -> set[int]:
        return {iid for owner, iid in keys if owner == project.casefold()}
