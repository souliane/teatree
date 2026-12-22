import json
import logging
import re
from urllib.parse import parse_qsl, unquote, urlsplit

import httpx
from django.utils import timezone

from teatree.config.repos_row import readable_declared_row
from teatree.forge_client.forge_download import capped, download, origin
from teatree.forge_client.pool import api as pooled_http
from teatree.forge_identity import api, grants
from teatree.forge_identity.introspect import project_visible
from teatree.forge_identity.types import Action, Identity, RefusalError
from teatree.ops.models import GitLabProject
from teatree.seam_default import overlay_settings
from teatree.utils.env import RUN_TASK_ENV, getenv
from teatree.utils.gitlab_project_path import canonical_project_path
from teatree.utils.secrets import SecretStoreError

logger = logging.getLogger(__name__)
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_PATH_CHARACTERS = 2048
TIMEOUT_SECONDS = 15.0
_PATH_HELP = "use a relative project API path: projects/<URL-encoded namespace/project or known id>/..."
RAW_READS = "a job log, an artifact or a project snippet"
_RAW_HELP = (
    f"a raw read takes {RAW_READS} only: projects/<project>/jobs/<id>/trace, "
    "projects/<project>/jobs/<id>/artifacts[/<file>] or projects/<project>/snippets/<id>/raw"
)
_RAW_TAIL = re.compile(r"jobs/\d+/(?:trace|artifacts(?:/[^?#]*)?)|snippets/\d+/raw")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_QUERY_OVERRIDES = frozenset({"sudo", "method", "_method"})


def _decoded(text: str) -> str:
    while (next_decoded := unquote(text)) != text:
        text = next_decoded
    return text


def _overrides(key: str) -> bool:
    """A query parameter that names a method, an identity or any kind of token is never the caller's to send."""
    name = _decoded(key).casefold()
    return name in _QUERY_OVERRIDES or "token" in name


def _query_pairs(query: str) -> list[tuple[str, str]]:
    """GitLab's query parser also splits on a semicolon, so the checks and the audit line do too."""
    return parse_qsl(query.replace(";", "&"), keep_blank_values=True)


def _audited(path: str) -> str:
    """The path as recorded: a query value that could carry a credential is replaced, its name kept."""
    parts = urlsplit(path[:MAX_PATH_CHARACTERS])
    query = "&".join(
        f"{key}=redacted" if _overrides(key) else f"{key}={value}" for key, value in _query_pairs(parts.query)
    )
    return parts.path + (f"?{query}" if query else "")


def _shape_refused(path: str, decoded: str) -> bool:
    return (
        len(path) > MAX_PATH_CHARACTERS
        or not path.startswith("projects/")
        or "#" in path
        or any(marker in decoded for marker in ("..", ":", "\\"))
        or bool(_CONTROL.search(decoded))
    )


def project_for(path: str) -> str:
    decoded = _decoded(path)
    parts = urlsplit(path)
    if _shape_refused(path, decoded) or any(_overrides(key) for key, _value in _query_pairs(parts.query)):
        raise ValueError(_PATH_HELP)
    ref = parts.path.split("/", 2)[1]
    if not ref.isdecimal() and not canonical_project_path(ref):
        raise ValueError(_PATH_HELP)
    project = GitLabProject.objects.path_for(ref)
    if not project:
        raise RefusalError(
            Action.READ,
            ref,
            "this project id has no cached path",
            remedy="use its URL-encoded namespace/project in the API path",
        )
    return project


def _raw_refused(path: str) -> bool:
    tail = path.split("/", 2)[2:]
    return not tail or not (_RAW_TAIL.fullmatch(tail[0]) and _RAW_TAIL.fullmatch(_decoded(tail[0])))


def _project_unreadable(identity: Identity) -> bool:
    """Only the project's own endpoint can say the identity lost the project; a probe that fails says nothing."""
    try:
        return not project_visible(identity.repo, identity.credential().value())
    except (httpx.HTTPError, KeyError, ValueError, TypeError):
        return False


def _denied(identity: Identity, response: httpx.Response) -> None:
    status = response.status_code
    if status not in {401, 403, 404}:
        return
    if status == httpx.codes.NOT_FOUND and not _project_unreadable(identity):
        response.raise_for_status()  # the project is readable: only this resource is missing
    api.denied(identity, status)
    on_project = " on the project itself" if status == httpx.codes.NOT_FOUND else ""
    grants.ask_for_access(
        Action.READ,
        identity.repo,
        f"GitLab answered HTTP {status}{on_project}",
        remedy=f"give {identity.account} read access to {identity.repo} or refresh its stored token",
    )


def _get_json(path: str, identity: Identity) -> bytes:
    with pooled_http.stream(
        "GET",
        f"{overlay_settings.GITLAB_URL.rstrip('/')}/{path}",
        headers={"PRIVATE-TOKEN": identity.credential().value()},
        timeout=TIMEOUT_SECONDS,
        follow_redirects=False,
    ) as response:
        _denied(identity, response)
        response.raise_for_status()
        body = capped(response, MAX_RESPONSE_BYTES)
    json.loads(body)
    return body


def _get_raw(path: str, identity: Identity) -> bytes:
    url = f"{overlay_settings.GITLAB_URL.rstrip('/')}/{path}"
    try:
        return download(url, identity.credential().value())
    except httpx.HTTPStatusError as exc:
        if origin(exc.response.url) == origin(httpx.URL(url)):
            _denied(identity, exc.response)
        raise


def read_json(path: str, *, why: str) -> str:
    return _read(path, why=why, raw=False).decode("utf-8-sig")


def read_raw(path: str, *, why: str) -> bytes:
    """One of the :data:`RAW_READS`, as the forge returns it, up to the download cap."""
    return _read(path, why=why, raw=True)


def _read(path: str, *, why: str, raw: bool) -> bytes:
    when = timezone.now()
    who = grants._who()  # noqa: SLF001 — the request uses the grant recorder's run identity
    identity = None
    try:
        project = project_for(path)
        if raw and _raw_refused(path):
            raise ValueError(_RAW_HELP)
        if getenv(RUN_TASK_ENV) and readable_declared_row().readable_repository(project, "gitlab") is None:
            raise RefusalError(
                Action.READ,
                project,
                "a run reads declared repositories only",
                remedy=f"add {project} to the repos row with the read action",
            )
        try:
            identity = api.resolve(project, Action.READ)
        except SecretStoreError as exc:
            raise RefusalError(Action.READ, project, "the worker could not read its stored credentials") from exc
        return _get_raw(path, identity) if raw else _get_json(path, identity)
    finally:
        logger.info(
            json.dumps(
                {
                    "event": "forge_read",
                    "who": who,
                    "path": _audited(path),
                    "why": why,
                    "raw": raw,
                    "when": when.isoformat(),
                    "fingerprint": identity.fingerprint if identity else "",
                },
                sort_keys=True,
            )
        )
