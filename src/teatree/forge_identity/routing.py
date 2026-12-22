from dataclasses import dataclass

from teatree.config.repo_entry_fields import DeclaredReposError
from teatree.core.models import GitHubAppInstallation
from teatree.core.self_forge_identities import declared_identities_for_url
from teatree.deploy_roles import deployed_role
from teatree.forge_identity import Action, Identity, Kind, Refusal, grants, resolve
from teatree.forge_identity.deployed_role import on_forge_writer
from teatree.forge_writer.github_app_tokens import APP_ACCOUNT
from teatree.forge_writer.gitlab_write_routing import writer_policy_refusal, writer_relay_for
from teatree.forge_writer.relay import ForgeWriterRelay
from teatree.forge_writer.venue import writes_with_its_own_login
from teatree.forge_writes.request import WriteRequest
from teatree.utils.forge import GITHUB_API_URL, GITLAB_API_URL

_PULL_REQUEST_WRITES = frozenset({"mr_create", "mr_edit"})
APP_OPENS = "the GitHub App opens the factory's pull requests where it is installed"


@dataclass(frozen=True, slots=True)
class WorkerRoute:
    relay: ForgeWriterRelay | None = None
    refusal: str = ""
    identity: Identity | None = None


def _app_route(request: WriteRequest) -> WorkerRoute:
    """The App's own pull request: the writer mints its token; a writer out of reach refuses, never falls back."""
    identity = Identity(Kind.BOT_ACCOUNT, APP_ACCOUNT, request.project_path, Action.MR_WRITE, 1, reason=APP_OPENS)
    if (relay := ForgeWriterRelay.for_venue()) is None:
        refusal = (
            f"the GitHub App opens the pull requests of {request.project_path}, and the forge writer is out of reach"
        )
        return WorkerRoute(refusal=refusal, identity=identity)
    return WorkerRoute(relay, identity=identity)


def worker_route(base_url: str, request: WriteRequest) -> WorkerRoute:
    if (
        request.kind in _PULL_REQUEST_WRITES
        and base_url == GITHUB_API_URL
        and not on_forge_writer()
        and GitHubAppInstallation.objects.opens_pull_requests_on(request.project_path)
    ):
        return _app_route(request)
    relay = writer_relay_for(base_url, request.project_path)
    if (
        request.kind in _PULL_REQUEST_WRITES
        and base_url == GITLAB_API_URL
        and not on_forge_writer()
        and (relay is not None or deployed_role())
    ):
        try:
            identity = resolve(request.project_path, Action.MR_WRITE, opening=request.kind == "mr_create")
        except (Refusal, DeclaredReposError) as exc:
            return WorkerRoute(refusal=str(exc))
        if identity.via == "direct":
            return WorkerRoute(identity=identity)
        relay = ForgeWriterRelay.for_venue()
        if relay is None:
            unreachable = grants.requested(
                Action.MR_WRITE,
                request.project_path,
                "the forge writer's socket is not reachable from this venue",
                remedy="run it on the worker host, which holds the writer socket",
            )
            return WorkerRoute(refusal=str(unreachable), identity=identity)
        return WorkerRoute(relay, identity=identity)
    refusal = "" if relay is None else writer_policy_refusal(request.method, request.endpoint)
    return WorkerRoute(relay, refusal, _own_login(base_url, request))


def _own_login(base_url: str, request: WriteRequest) -> Identity:
    account = next(iter(declared_identities_for_url(base_url)), "factory bot")
    kind = Kind.USER_FALLBACK if writes_with_its_own_login() else Kind.BOT_ACCOUNT
    return Identity(kind, account, request.project_path, Action.MR_WRITE, 1, reason="the instance's own login")
