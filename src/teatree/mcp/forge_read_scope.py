"""What a forge read tool reads: a declared repository its caller may read, addressed only by the parts checked here.

Every argument of a forge read passes one check by its name before the tool runs, and the tool receives the value
the check built (a canonical project path, an item address rebuilt on the server the read asks), never the text it was
sent. A listing that spans repositories keeps only the items of repositories the caller may read.
"""

import functools
import inspect
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final, cast
from urllib.parse import urlsplit

from asgiref.sync import sync_to_async
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from teatree.backends.types import Service
from teatree.config.repos_row import DeclaredReposError, readable_declared_row
from teatree.core.intake.forge_payload import web_page_of
from teatree.mcp.access import Caller, CallerKind, current_caller
from teatree.mcp.service_resolver import FORGE_CLIENTS
from teatree.types import AskerLevel
from teatree.utils.forge import PULL_REQUEST_PATHS
from teatree.utils.forge_repository import canonical_github_repository
from teatree.utils.gitlab_project_path import canonical_project_path
from teatree.utils.url_slug import GitLabIssuePath, pr_ref_from_url, project_slug_from_ref

#: The attribute a read carries once its arguments are checked.
CHECKED_MARK: Final = "forge_read_checked"
_LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,98}(?:\[bot\])?")
_GITHUB_ISSUE_PATH = re.compile(r"/(?P<slug>[^/]+/[^/]+)/issues/(?P<number>[0-9]+)/?")
_ISSUE_PATHS: Final = {"github": "issues", "gitlab": "-/issues"}


class ForgeReadRefusedError(ToolError):
    """A forge read argument that names no repository its caller may read, or is not in the shape the tool takes."""

    def __init__(self, why: str) -> None:
        super().__init__(f"forge read refused: {why}")


@dataclass(frozen=True, slots=True)
class ForgeReadScope:
    """The repositories one caller reads on one forge: declared with ``read``; a colleague's on the product workflow."""

    forge: str
    colleague: bool

    @classmethod
    def of(cls, forge: str, caller: Caller) -> "ForgeReadScope":
        admin_or_run = caller.role is AskerLevel.ADMIN or caller.kind is CallerKind.RUN
        return cls(forge, colleague=not admin_or_run)

    def repository(self, repo: object) -> str:
        text = repo.strip() if isinstance(repo, str) else ""
        project = canonical_github_repository(text) if self.forge == "github" else canonical_project_path(text)
        if not project:
            why = f"{text!r} is not a {self.forge} project path such as acme/shop"
            raise ForgeReadRefusedError(why)
        try:
            declared = readable_declared_row().readable_repository(project, self.forge)
        except DeclaredReposError as exc:
            why = f"{project}: {exc}"
            raise ForgeReadRefusedError(why) from exc
        if declared is None:
            why = f"{project} is not declared readable: add it to the repos row with the read action"
            raise ForgeReadRefusedError(why)
        if self.colleague and not declared.product_workflow:
            why = f"{project} is read by admins only"
            raise ForgeReadRefusedError(why)
        return declared.canonical_path

    def _server(self, url: str) -> str:
        """The web server the read's own client asks, which *url* must be an address on."""
        server = FORGE_CLIENTS[Service(self.forge)].answering_server()
        location = urlsplit(url.strip())
        if f"{location.scheme}://{location.netloc}".casefold() != server:
            why = f"{url!r} is not an address on {server}"
            raise ForgeReadRefusedError(why)
        return server

    def pull_request(self, url: object) -> str:
        text = url if isinstance(url, str) else ""
        server = self._server(text)
        ref = pr_ref_from_url(text)
        if ref is None or ref.host_kind != self.forge or urlsplit(text).query or urlsplit(text).fragment:
            why = f"{text!r} is not a {self.forge} pull request address"
            raise ForgeReadRefusedError(why)
        return f"{server}/{self.repository(ref.slug)}/{PULL_REQUEST_PATHS[self.forge]}/{ref.pr_id}"

    def issue(self, url: object) -> str:
        text = url if isinstance(url, str) else ""
        server = self._server(text)
        location = urlsplit(text)
        if self.forge == "github":
            found = _GITHUB_ISSUE_PATH.fullmatch(location.path)
            slug, number = (found["slug"], found["number"]) if found else ("", "")
        else:
            gitlab = GitLabIssuePath.parse(location.path)
            slug, number = gitlab or ("", "")
        if not slug or location.query or location.fragment:
            why = f"{text!r} is not a {self.forge} issue address"
            raise ForgeReadRefusedError(why)
        return f"{server}/{self.repository(slug)}/{_ISSUE_PATHS[self.forge]}/{number}"

    def login(self, name: object) -> str:  # noqa: PLR6301 — one of the checks the argument table names by argument
        """An account name, or ``""`` for a filter left out."""
        text = name if isinstance(name, str) else "-"
        if text and not _LOGIN.fullmatch(text):
            why = f"{text!r} is not an account name"
            raise ForgeReadRefusedError(why)
        return text

    def readable(self, item: object) -> bool:
        """Whether a listed *item* names a repository this scope reads; an item that names none is not kept."""
        location = urlsplit(web_page_of(item) if isinstance(item, dict) else "")
        if f"{location.scheme}://{location.netloc}".casefold() not in FORGE_CLIENTS[Service(self.forge)].read_servers():
            return False
        try:
            self.repository(project_slug_from_ref(location.geturl()))
        except ForgeReadRefusedError:
            return False
        return True


def _number(_scope: ForgeReadScope, value: object) -> object:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        why = f"{value!r} is not a pull request number"
        raise ForgeReadRefusedError(why)
    return value


def _as_given(_scope: ForgeReadScope, value: object) -> object:
    return value


type _Check = Callable[[ForgeReadScope, Any], object]

#: How each argument a forge read takes is checked; a read with an argument not named here is never registered.
ARGUMENT_CHECKS: Final[Mapping[str, _Check]] = {
    "repo": ForgeReadScope.repository,
    "pr_url": ForgeReadScope.pull_request,
    "issue_url": ForgeReadScope.issue,
    "author": ForgeReadScope.login,
    "reviewer": ForgeReadScope.login,
    "assignee": ForgeReadScope.login,
    "pr_iid": _number,
    # A search's words and filters, kept in the repository the checked ``repo`` names or filtered from the listing.
    "query": _as_given,
    "state": _as_given,
    "updated_after": _as_given,
}


class UncheckedArgumentError(RuntimeError):
    """A forge read takes an argument :data:`ARGUMENT_CHECKS` has no check for."""


def checked_read[**P, R](forge: str, read: Callable[P, R], *, spans_repositories: bool = False) -> Callable[P, R]:
    """*read* called only with its arguments checked for the caller; a listing of many repositories filtered."""
    parameters = inspect.signature(read).parameters
    if unchecked := sorted(set(parameters) - set(ARGUMENT_CHECKS)):
        name = getattr(read, "__name__", read)
        msg = f"forge read {name} takes {', '.join(unchecked)}, which no check in ARGUMENT_CHECKS covers"
        raise UncheckedArgumentError(msg)

    @functools.wraps(read)
    def guarded(*args: P.args, **kwargs: P.kwargs) -> R:
        bound = inspect.signature(read).bind(*args, **kwargs)
        scope = ForgeReadScope.of(forge, current_caller())
        result = cast("Callable[..., R]", read)(
            **{name: ARGUMENT_CHECKS[name](scope, value) for name, value in bound.arguments.items()}
        )
        if spans_repositories and isinstance(result, list):
            return cast("R", [item for item in result if scope.readable(item)])
        return result

    setattr(guarded, CHECKED_MARK, True)
    return guarded


def register_read(
    server: MCPServer, service: Service, prefix: str, read: Callable[..., Any], *, spans_repositories: bool = False
) -> None:
    """Register *read* as ``<prefix>_<name>``: run off the event loop, on the arguments its caller may read."""
    guarded = checked_read(service.value, read, spans_repositories=spans_repositories)

    @functools.wraps(guarded)
    async def tool(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the wrapped read's own types
        return await sync_to_async(guarded, thread_sensitive=True)(*args, **kwargs)

    server.add_tool(tool, name=f"{prefix}_{tool.__name__}", annotations=ToolAnnotations(read_only_hint=True))
