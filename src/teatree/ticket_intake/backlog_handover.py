from collections.abc import Iterable
from dataclasses import dataclass, field

import httpx
from django.db import transaction
from django.db.models import QuerySet

from teatree.core.intake.label_admission import payload_labels
from teatree.core.models import Ticket
from teatree.core.overlay import OverlayConfig
from teatree.forge_client.gitlab_issues import GitLabIssues
from teatree.forge_writes.bot_authored_repos import bot_authored_slugs
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.seam_default.repos import declared_repos
from teatree.ticket_intake.factory_instance import FactoryInstance, box_markers, this_box, valid_box_name
from teatree.ticket_intake.factory_presence import IssueKey, issue_key, working_issue_keys
from teatree.utils.run import redact_secrets
from teatree.visibility import LABEL_SCOPE


@dataclass(slots=True)
class HandoverResult:
    movable: list[str] = field(default_factory=list)
    held: list[str] = field(default_factory=list)
    set_aside: dict[int, str] = field(default_factory=dict)
    outside: list[str] = field(default_factory=list)
    unreadable: dict[str, str] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return bool(self.movable or self.held or self.set_aside or self.outside or self.unreadable)


@dataclass(slots=True)
class BacklogHandover:
    config: OverlayConfig
    to: str
    client: httpx.Client | None = None
    result: HandoverResult = field(default_factory=HandoverResult, init=False)

    @property
    def target(self) -> str:
        return FactoryInstance.label_of(self.to)

    def run(self, *, apply: bool) -> HandoverResult:
        here = this_box(self.config)
        if not here:
            msg = "this box has no valid factory_instance_name, so it marks no issue to hand over"
            raise ValueError(msg)
        if not valid_box_name(self.to) or self.to == here:
            msg = f"--to {self.to!r} must name another box"
            raise ValueError(msg)
        source = FactoryInstance.label_of(here)
        own = sorted(bot_authored_slugs())
        forges = {project: GitLabIssues.presence(self.config, project, client=self.client) for project in own}
        self._refuse_unknown_target(forges)
        working = working_issue_keys()
        for project, forge in forges.items():
            self._hand_over_project(forge, project, source, working, apply=apply)
        # the bot's token reads outside projects too; the per-remote lookup would hand back the owner's
        reader = forges[own[0]]
        for project in sorted(set(declared_repos().issue_project_paths) - bot_authored_slugs()):
            self._report_outside(reader, project, source)
        return self.result

    @staticmethod
    def _known_boxes(labels: Iterable[str]) -> frozenset[str]:
        names = (label.removeprefix(LABEL_SCOPE) for label in box_markers(labels))
        return frozenset(name for name in names if valid_box_name(name))

    def _refuse_unknown_target(self, forges: dict[str, GitLabIssues]) -> None:
        for project, forge in forges.items():
            known = self._known_boxes(forge.label_names(project, search=LABEL_SCOPE))
            if self.to not in known:
                msg = (
                    f"--to {self.to!r} is no box {project} has a {LABEL_SCOPE} label for; "
                    f"it has: {', '.join(sorted(known)) or 'none'}"
                )
                raise ValueError(msg)

    def _hand_over_project(
        self, forge: GitLabIssues, project: str, source: str, working: set[IssueKey], *, apply: bool
    ) -> None:
        for issue in forge.opened(project, "issues", label=source):
            if box_markers(payload_labels(issue)) != {source}:
                continue
            url = issue["web_url"]
            if issue_key(url) in working:
                self.result.held.append(url)
            elif not apply:
                self.result.movable.append(url)
                self.result.set_aside |= {ticket.pk: url for ticket in self._unstarted(url)}
            elif (aside := self._hand_over(forge, project, issue, source)) is None:
                self.result.held.append(url)
            else:
                self.result.movable.append(url)
                self.result.set_aside |= aside

    def _report_outside(self, forge: GitLabIssues, project: str, source: str) -> None:
        try:
            issues = forge.opened(project, "issues", label=source)
        except httpx.HTTPError as exc:
            first_line = str(exc).split("\n", 1)[0]
            self.result.unreadable[project] = redact_secrets(f"{type(exc).__name__}: {first_line}")
            return
        self.result.outside += [issue["web_url"] for issue in issues if box_markers(payload_labels(issue)) == {source}]

    @staticmethod
    def _authored(issue_url: str) -> QuerySet[Ticket]:
        return Ticket.objects.matching_issue(issue_url).filter(overlay=FACTORY_OVERLAY, role=Ticket.Role.AUTHOR)

    def _unstarted(self, issue_url: str) -> QuerySet[Ticket]:
        return self._authored(issue_url).filter(state=Ticket.State.NOT_STARTED)

    def _hand_over(self, forge: GitLabIssues, project: str, issue: dict, source: str) -> dict[int, str] | None:
        aside = self._set_aside(issue["web_url"])
        if aside is None:
            return None
        try:
            self._move(forge, project, issue, source)
        except Exception:
            self._put_back(aside)
            raise
        return aside

    def _set_aside(self, issue_url: str) -> dict[int, str] | None:
        with transaction.atomic():
            tickets = list(self._authored(issue_url).select_for_update())
            # the box may have started the issue since run() read its working set; the locked re-read decides
            if issue_key(issue_url) in working_issue_keys():
                return None
            unstarted = [ticket for ticket in tickets if ticket.state == Ticket.State.NOT_STARTED]
            for ticket in unstarted:
                ticket.ignore()
                ticket.save()
        return {ticket.pk: issue_url for ticket in unstarted}

    @staticmethod
    def _put_back(aside: dict[int, str]) -> None:
        with transaction.atomic():
            for ticket in Ticket.objects.select_for_update().filter(pk__in=aside.keys(), state=Ticket.State.IGNORED):
                ticket.unignore()
                ticket.save(update_fields=["state", "extra"])

    def _move(self, forge: GitLabIssues, project: str, issue: dict, source: str) -> None:
        moved = forge.update(project, issue["iid"], {"add_labels": self.target, "remove_labels": source})
        if box_markers(payload_labels(moved)) != {self.target}:
            msg = f"GitLab did not confirm {self.target} alone on {issue['web_url']}"
            raise ValueError(msg)
