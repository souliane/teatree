"""``t3 <overlay> events`` — where GitLab events come from, and what became of the ones that failed.

Non-zero exits use ``raise SystemExit(N)`` — this runs under Django's ``call_command``.
"""

import sys
from collections.abc import Iterable
from datetime import datetime
from functools import partial
from typing import Annotated

import typer
from django_typer.management import TyperCommand, command, initialize

from teatree.backends.github import GitHubCodeHost
from teatree.backends.gitlab.api import GitLabAPI
from teatree.backends.gitlab.project_hooks import (
    HookInventoryUnreadableError,
    HookTarget,
    InvalidSigningTokenError,
    ProjectNotFoundError,
    checked_signing_token,
    ensure_project_hook,
    read_project_hooks,
)
from teatree.core.factory.gitlab_events_health import last_arrivals
from teatree.core.forge_host_factory import code_host_for_writing
from teatree.core.intake.replay_projects import followed_gitlab_jobs, tracked_issue_projects, tracked_projects
from teatree.core.models import IncomingEvent, ReplayCursor
from teatree.core.send_proxy import OutboundBlockedError
from teatree.core.views import _webhook_persistence
from teatree.loop.scanners.github_replay import GitHubIssueReplayScanner, GitHubReplayScanner
from teatree.loop.scanners.gitlab_replay import GitLabIssueReplayScanner, GitLabJobReplayScanner, GitLabReplayScanner
from teatree.loop.scanners.replay_driver import Replayed
from teatree.secret_store.factory_secrets import first_line
from teatree.secret_store.secret_registry import GITHUB_HOOK_WEBHOOK
from teatree.utils.mounted_secrets import mounted_payload
from teatree.utils.receiver_address import RECEIVER_URL_SETTING, github_hook_url
from teatree.utils.run import CommandFailedError

PROJECT_HELP = "A project path; repeat it. Default: every project followed (our merge requests, the overlay's own)."


def _connected(slug: str, url: str, secret: str, *, dry_run: bool) -> tuple[str, str]:
    """What became of *slug*'s hook, or why it was not connected."""
    host = code_host_for_writing(f"https://github.com/{slug}")
    if not isinstance(host, GitHubCodeHost):
        return "", "no login may write there"
    try:
        done = host.ensure_repository_hook(slug, url=url, secret=secret, dry_run=dry_run)
    except (CommandFailedError, OutboundBlockedError) as exc:
        return "", str(exc)
    return (f"would be {done}" if dry_run and done == "created" else done), ""


class Command(TyperCommand):
    @initialize()
    def init(self) -> None:
        """``t3 <overlay> events`` group root."""

    @command()
    def hooks(
        self,
        url: Annotated[str, typer.Option("--url", help="Where GitLab delivers: the relay.")] = "",
        project: Annotated[list[str] | None, typer.Option("--project", help=PROJECT_HELP)] = None,
        *,
        list_only: Annotated[
            bool,
            typer.Option(
                "--list",
                help="Read each project's hooks and say what is wrong with them; writes nothing, needs no token.",
            ),
        ] = False,
        dry_run: Annotated[bool, typer.Option("--dry-run", help="Say what would change; write nothing.")] = False,
        signing_token_stdin: Annotated[
            bool,
            typer.Option(
                "--signing-token-stdin",
                help="Read the relay's signing token (whsec_...) from stdin; sent on every run, so it also rotates it.",
            ),
        ] = False,
    ) -> None:
        """Make each project deliver merge request, note, pipeline, push and issue events to the URL."""
        if list_only:
            self._list_hooks(project or tracked_projects("gitlab"), url)
            return
        if not url:
            self.stderr.write("  refusing: --url names where GitLab delivers")
            raise SystemExit(2)
        if not signing_token_stdin:
            self.stderr.write("  refusing: --signing-token-stdin is required, the relay refuses an unsigned delivery")
            raise SystemExit(2)
        try:
            signing_token = checked_signing_token(sys.stdin.read())
        except InvalidSigningTokenError as refusal:
            self.stderr.write(f"  refusing: {refusal}")
            raise SystemExit(2) from None
        api = GitLabAPI()
        failed = False
        for path in project or tracked_projects("gitlab"):
            try:
                done = ensure_project_hook(api, path, HookTarget(url, signing_token), dry_run=dry_run)
            except ProjectNotFoundError:
                self.stderr.write(f"  {path}: no such project, or no access to it")
                failed = True
                continue
            except HookInventoryUnreadableError as exc:
                self.stderr.write(f"  {path}: unreadable, {exc}")
                failed = True
                continue
            self.stdout.write(f"  {path}: {'would be ' if dry_run else ''}{done}")
        if failed:
            raise SystemExit(1)

    @command(name="github-hooks")
    def github_hooks(
        self,
        repo: Annotated[list[str] | None, typer.Option("--repo", help="A GitHub owner/name; repeat it.")] = None,
        *,
        dry_run: Annotated[bool, typer.Option("--dry-run", help="Say what would change; write nothing.")] = False,
    ) -> None:
        """Make each GitHub repository deliver the events the receiver takes to it, signed with the hooks' secret."""
        url, secret = github_hook_url(), first_line(mounted_payload(GITHUB_HOOK_WEBHOOK.ids.cluster) or "")
        if not (repo and url and secret):
            self.stderr.write(
                f"  refusing: name --repo, set {RECEIVER_URL_SETTING} to the receiver's https origin, and mount "
                f"{GITHUB_HOOK_WEBHOOK.ids.cluster}"
            )
            raise SystemExit(2)
        outcomes = {slug: _connected(slug, url, secret, dry_run=dry_run) for slug in repo}
        for slug, (done, refusal) in outcomes.items():
            if done:
                self.stdout.write(f"  {slug}: {done}")
            else:
                self.stderr.write(f"  {slug}: not connected ({refusal})")
        if any(refusal for _done, refusal in outcomes.values()):
            raise SystemExit(1)

    def _list_hooks(self, projects: Iterable[str], url: str) -> None:
        api, red = GitLabAPI(), False
        for path in projects:
            try:
                reading = read_project_hooks(api, path)
            except ProjectNotFoundError:
                self.stdout.write(f"  {path}: RED no such project, or no access to it")
                red = True
                continue
            arrived = last_arrivals([path]).get(path)
            last = f"{arrived:%Y-%m-%d %H:%M} UTC" if arrived else "never"
            if reading.unreadable:
                self.stdout.write(f"  {path}: RED unreadable, {reading.unreadable}; last arrival {last}")
                red = True
                continue
            for hook in reading.hooks:
                families = ", ".join(sorted(hook.families))
                self.stdout.write(f"  {path}: hook {hook.hook_id} {hook.url}  families {families}  last arrival {last}")
            for problem in reading.problems(url):
                self.stdout.write(f"  {path}: RED {problem}")
                red = True
        if red:
            raise SystemExit(1)

    @command(name="dead-letters")
    def dead_letters(self) -> None:
        """List the deliveries whose handling kept failing, newest first."""
        rows = IncomingEvent.objects.dead_lettered()
        for event in rows:
            what = "/".join(part for part in (event.source, event.event_name, event.action) if part)
            self.stdout.write(
                f"  {event.pk}  {what}  {event.channel_ref}!{event.thread_ref}  {event.attempts} attempts  "
                f"{event.dead_lettered_at:%Y-%m-%d %H:%M} UTC  {event.last_error[:120]}"
            )
        if not rows:
            self.stdout.write("  none")

    @command()
    def replay(self, event_id: Annotated[int, typer.Argument(help="The id `dead-letters` lists.")]) -> None:
        """Hand a stored delivery back to its handlers with a fresh retry budget; finished reactions stay done."""
        event = IncomingEvent.objects.filter(pk=event_id).first()
        if event is None:
            self.stderr.write(f"  {event_id}: no such stored delivery")
            raise SystemExit(1)
        try:
            _webhook_persistence.replay(event)
        except _webhook_persistence.ReplayRefusedError as refusal:
            self.stderr.write(f"  {event_id}: not replayed, {refusal}")
            raise SystemExit(1) from None
        self.stdout.write(f"  {event_id}: handed back to its handlers")

    @command(name="catch-up")
    def catch_up(
        self,
        project: Annotated[list[str] | None, typer.Option("--project", help=PROJECT_HELP)] = None,
        since: Annotated[
            str, typer.Option("--since", help="Replay from this ISO time instead of the project's cursor.")
        ] = "",
    ) -> None:
        """Replay what changed in each project into the event route; a change already received is a duplicate.

        A named project is a GitLab path; with none named, the followed GitHub repositories are replayed too.
        """
        scanner, job_scanner = (
            GitLabReplayScanner(projects=partial(tracked_projects, "gitlab")),
            GitLabJobReplayScanner(jobs=dict),
        )
        issue_scanner = GitLabIssueReplayScanner(projects=partial(tracked_issue_projects, "gitlab"))
        followed, jobs, issues = tracked_projects("gitlab"), followed_gitlab_jobs(), tracked_issue_projects("gitlab")
        from_when = datetime.fromisoformat(since) if since else None
        for path in project or {**dict.fromkeys(jobs), **dict.fromkeys(issues), **followed}:
            replayed = job_scanner.replay_project(path, jobs.get(path, frozenset()), since=from_when)
            if project or path in followed:
                replayed += scanner.replay_project(path, since=from_when, followed_since=followed.get(path))
            if project or path in issues:
                replayed += issue_scanner.replay_project(path, since=from_when)
            self._report(path, replayed)
        if not project:
            self._catch_up_github(from_when)

    def _catch_up_github(self, from_when: datetime | None) -> None:
        followed, issues = tracked_projects("github"), tracked_issue_projects("github")
        scanner, issue_scanner = GitHubReplayScanner(projects=dict), GitHubIssueReplayScanner(projects=dict)
        for path in {**dict.fromkeys(issues), **followed}:
            replayed = Replayed()
            if path in followed:
                replayed += scanner.replay_project(path, since=from_when, followed_since=followed[path])
            if path in issues:
                replayed += issue_scanner.replay_project(path, since=from_when)
            self._report(ReplayCursor.project_key("github", path), replayed)

    def _report(self, path: str, replayed: Replayed) -> None:
        skipped = f", {replayed.skipped} skipped for naming no identity" if replayed.skipped else ""
        self.stdout.write(f"  {path}: {replayed.new} new, {replayed.duplicate} already received{skipped}")
