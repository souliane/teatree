import logging
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from django.db import DatabaseError

from teatree.config.repos_row import RepoAction
from teatree.core.session_identity import current_session_id
from teatree.deploy_roles import deployed_role
from teatree.forge_identity import Action, Identity, Kind, Refusal, TokenHandle, resolve
from teatree.forge_identity.merge_request_opening import merge_request_opening
from teatree.forge_identity.readers import github_reader, reading_pick
from teatree.forge_writes import log_line
from teatree.forge_writes.bot_authored_repos import bot_authored_slugs
from teatree.forge_writes.limits import WriteLimits
from teatree.ops.models import ForgeWrite
from teatree.seam_default.credentials import factory_bot_token
from teatree.utils.forge import FORGE_HOSTS, PUSH_TOKEN_ENV
from teatree.utils.gitlab_project_path import canonical_project_path, not_a_project
from teatree.utils.repo_argument import NotAProjectError, project_of_repo_argument, remote_project

logger = logging.getLogger(__name__)


_FORGE_BY_HOST = {host: forge for forge, host in FORGE_HOSTS.items()}


@dataclass(frozen=True, slots=True)
class PushLane:
    token: str = field(repr=False)
    detail: str
    push_options: tuple[str, ...] = ()
    forge: str = "gitlab"
    #: ``None`` where the API may open the merge request; else why this push does not open it, ``""`` when it does.
    push_only_hold: str | None = None
    merge_from: str = ""

    @property
    def env(self) -> dict[str, str]:
        return {PUSH_TOKEN_ENV[self.forge]: self.token} if self.token else {}


def push_lane(repo_path: str | Path, forge: str, remote: str = "origin", opens: str = "") -> PushLane | None:
    """The token and options a push of *repo_path* carries; *opens* names the branch whose merge request it opens."""
    if forge not in FORGE_HOSTS or not deployed_role():
        return None
    repo = remote_project(Path(repo_path), host=FORGE_HOSTS[forge], remote=remote, push=True)
    if not repo:
        return None
    try:
        identity = resolve(repo, Action.GIT_PUSH, forge=forge)
    except Refusal as exc:
        return PushLane("", str(exc), forge=forge)
    note_push_identity(identity)
    if repo in bot_authored_slugs(forge=forge):
        return None
    token = identity.credential().value()
    if identity.kind is not Kind.USER_FALLBACK or forge != "gitlab":
        return PushLane(token, identity.label, forge=forge)
    opening = merge_request_opening(repo)
    pushed = opening.opening_push(repo_path, opens, repo)
    held = pushed.withheld if opening.by_push_only else None
    return PushLane(token, identity.label, pushed.options, push_only_hold=held, merge_from=pushed.merge_from)


def direct_token(remote: str, forge: str, action: Action) -> str:
    """The token the ladder picks for *action* on *remote* when it acts directly; ``""`` when it refuses or relays."""
    try:
        identity = resolve(remote, action, forge=forge)
    except Refusal as exc:
        logger.info(
            "no direct %s identity for %s (%s)", action.value, exc.repo or "an unnamed project", type(exc).__name__
        )
        return ""
    if identity.via != "direct" or identity.token is None:
        return ""
    return identity.credential().value()


def note_push_identity(identity: Identity) -> None:
    _record_choice(identity)
    if identity.kind is Kind.USER_FALLBACK:
        _audit(identity)


def _record_choice(identity: Identity) -> None:
    try:
        ForgeWrite.objects.record_choice(
            identity.written_as, project_path=identity.repo, run_id=current_session_id() or "no session"
        )
    except DatabaseError:
        logger.warning("the choice of %s could not be recorded", identity.label, exc_info=True)


def _audit(identity: Identity) -> None:
    line = f"{identity.label} · run {current_session_id() or 'no session'}"
    logger.info(line)
    try:
        log_line.post_text(line, WriteLimits.current())
    except Exception:
        logger.warning("the identity choice was logged locally; its channel line failed", exc_info=True)


def git_login(path: str, verb: str) -> None:
    if verb != "get":
        return
    if "://" not in path:
        _gitlab_login(path)
        return
    # A general helper is asked for every host: only a forge's own https address is answered, by that forge's arm.
    parts = urlsplit(path)
    forge = _FORGE_BY_HOST.get(parts.netloc, "") if parts.scheme == "https" else ""
    if forge == "github":
        _github_login(project_of_repo_argument(path))
    elif forge == "gitlab":
        _gitlab_login(path)
    else:
        sys.stderr.write("no git login for a remote that is not a forge's https address\n")


def _gitlab_login(path: str) -> None:
    raw = path
    try:
        path = canonical_project_path(project_of_repo_argument(raw))
    except NotAProjectError as exc:
        sys.stderr.write(f"{exc}\n")
        return
    if not path:
        sys.stderr.write(f"{not_a_project(raw)}\n")
        return
    if refusal := RepoAction.READ.refusal(path, forge="gitlab"):
        sys.stderr.write(f"{refusal}\n")
        return
    # Fetch, clone and push all log in as the factory bot; a project read token serves only a venue without one.
    if token := factory_bot_token():
        sys.stdout.write(TokenHandle(token).git_login())
        return
    if (identity := reading_pick(path, "gitlab", resolve)) is not None:
        sys.stdout.write(identity.credential().git_login())


def _github_login(slug: str) -> None:
    if (identity := github_reader(slug)) is not None:
        sys.stdout.write(identity.credential().git_login())
