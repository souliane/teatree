import httpx

from teatree.backends.http_retry import CONNECT_ERRORS
from teatree.box_probe.box_probe_rows import Row, State
from teatree.config.repos_row import DeclaredReposError
from teatree.core.backend_factory import code_host_from_overlay
from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.overlay_loader import get_overlay
from teatree.seam_default.credentials import FACTORY_OVERLAY

FOLLOWUP_CHECK = "followup-repos"


def followup_repos_row() -> Row:
    host = code_host_from_overlay(FACTORY_OVERLAY)
    if host is None:
        return Row(
            FOLLOWUP_CHECK, State.WARN, "no GitLab backend resolves, so the followed-up repositories were not probed"
        )
    try:
        slugs = get_overlay(FACTORY_OVERLAY).get_followup_repos()
    except DeclaredReposError as exc:
        return Row(FOLLOWUP_CHECK, State.WARN, f"the declared repositories cannot be used: {exc}")
    if not slugs:
        return Row(FOLLOWUP_CHECK, State.WARN, "no followed-up repository is declared, so none was probed")
    return _probed(host, slugs)


def _probed(host: CodeHostBackend, slugs: list[str]) -> Row:
    unreadable: list[str] = []
    for slug in slugs:
        try:
            project = host.get_repo(repo=slug)
        except (*CONNECT_ERRORS, httpx.TimeoutException):
            return Row(
                FOLLOWUP_CHECK,
                State.WARN,
                "GitLab unreachable or too slow to answer, so the followed-up repositories were not probed",
            )
        except httpx.HTTPStatusError as exc:
            unreadable.append(f"{slug} (HTTP {exc.response.status_code})")
        except httpx.HTTPError as exc:
            unreadable.append(f"{slug} ({type(exc).__name__})")
        else:
            if project.get("error"):
                unreadable.append(f"{slug} (404)")
    if not unreadable:
        return Row(
            FOLLOWUP_CHECK,
            State.OK,
            f"all {len(slugs)} followed-up repositories are readable by the factory GitLab login",
        )
    listed = ", ".join(unreadable)
    return Row(
        FOLLOWUP_CHECK,
        State.WARN,
        f"{len(unreadable)} of {len(slugs)} followed-up repositories unreadable by the factory GitLab login: {listed}",
    )
