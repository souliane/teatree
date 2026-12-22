"""GitLab REST/GraphQL transport — the raw HTTP concern.

Split out of :mod:`teatree.backends.gitlab.api` so the TRANSPORT (auth, retries,
offset pagination, the TTL response cache, uploads, GraphQL) lives apart from the
DOMAIN queries (:class:`~teatree.backends.gitlab.api.GitLabAPI`'s MR / issue /
pipeline reads) that are layered on top of it. ``api`` re-exports every name below,
so existing importers are unchanged.

Two reliability invariants govern every request:

*   **Fail loud on a missing credential.** A request with no resolved token
    raises :class:`~teatree.core.backend_protocols.BackendResolutionError` rather
    than returning ``None`` / ``[]`` / ``0`` — a credential outage must never be
    indistinguishable from "the API returned nothing" (which would let, e.g., a
    merge-authorising approval read silently degrade to an empty answer).
*   **Bounded retry on transient failures.** Naked ``httpx`` calls broke a whole
    loop tick on a single transient ``502`` / ``429`` / connect timeout. Every
    request now runs under :meth:`GitLabHTTPClient._run` — a bounded exponential
    backoff that honours ``Retry-After`` and is gated by both the failure class
    and the call's idempotency, mirroring
    :class:`teatree.backends.slack.http.SlackHttpClient`.
"""

import logging
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from urllib.parse import quote

import httpx

from teatree.backends.forge_pool import client_for_url
from teatree.backends.gitlab.pagination import PageTotals
from teatree.backends.gitlab.payloads import WorkItemRef
from teatree.backends.http_retry import CONNECT_ERRORS, BoundedRetryTransport, SleepFn, env_float
from teatree.config.repos_row import DeclaredReposError, DeclaredRow, RepoAction, allows, readable_declared_row
from teatree.core.backend_protocols import BackendResolutionError
from teatree.core.overlays.forge_write_hook import forge_write_hook
from teatree.core.overlays.overlay_credentials import overlay_pass_key
from teatree.llm.credentials import Credential, CredentialError, CredentialSpec
from teatree.utils.forge import GITLAB_API_URL
from teatree.utils.gitlab_project_path import project_of_item_url, project_ref_of
from teatree.utils.repo_argument import DOT_SEGMENT_REFUSAL, has_dot_segment

logger = logging.getLogger(__name__)

type RawMR = dict[str, object]
"""One raw GitLab JSON object as the REST API returns it (MR, issue, note, upload...).

The transport cannot know the shape of an arbitrary endpoint's payload, so the named
alias IS the typed contract here: "an untyped JSON object straight off the wire".
Callers narrow it at the domain layer (``api.GitLabAPI``) or at the host boundary.
"""

_MAX_PAGES = 100
_PROJECT_COLLECTION = re.compile(r"(?:groups/[^/]+/|users/[^/]+/)?(?:issues|merge_requests|projects|shared_projects)")

_DEFAULT_TIMEOUT_SECONDS = 10.0
_UPLOAD_TIMEOUT_SECONDS = 30.0
_GRAPHQL_COMMENT_OR_STRING = re.compile(r'"""[\s\S]*?"""|"(?:\\.|[^"\\\n])*"|#[^\n]*')
_GRAPHQL_MUTATION = re.compile(r"\bmutation\b", re.IGNORECASE)

# Statuses at or above which a write is a failure the caller may drop on the floor;
# the transport logs it so a failed MR update / note post never vanishes silently.
_HTTP_ERROR_FLOOR = 400


@dataclass(frozen=True, slots=True)
class ProjectInfo:
    project_id: int
    path_with_namespace: str
    short_name: str
    default_branch: str = "main"
    allow_merge_on_skipped_pipeline: bool | None = None


class GitLabTokenCredential(Credential):
    """The GitLab PAT — resolved env-first, ``pass``-fallback, through the audited seam.

    Routes GitLab-token resolution through the provider-neutral
    :class:`~teatree.llm.credentials.Credential` machinery (env wins, then the
    ``pass`` store) instead of an ad-hoc ``os.environ.get`` + ``read_pass`` pair,
    so the lookup is testable with injected sources and a rotated ``GITLAB_TOKEN``
    env value always overrides a stale ``pass`` entry. There is no default entry:
    the ``pass`` fallback reads what the ``gitlab_token_pass_key`` setting routes to,
    and the fail-loud-on-empty guarantee is enforced at the transport boundary via
    :meth:`GitLabHTTPClient._require_token`.
    """

    spec = CredentialSpec(env_var="GITLAB_TOKEN", conflicting_vars=(), routing_setting="gitlab_token_pass_key")


def _resolve_token() -> str:
    """Resolve a GitLab token (env wins, then ``pass``), or ``""`` when neither yields one.

    Returns ``""`` (rather than raising) so a tokenless :class:`GitLabHTTPClient`
    can still be CONSTRUCTED — the loud failure is deferred to the point of use
    (:meth:`GitLabHTTPClient._require_token`), which lets a resolve-or-skip caller
    check ``.token`` presence before issuing any request.
    """
    try:
        return GitLabTokenCredential(pass_path_override=overlay_pass_key("gitlab_token") or None).resolve()
    except CredentialError:
        return ""


def parent_ids(commit: object) -> list[str] | None:
    """The parent shas a GitLab commit body names, ``None`` when it names none."""
    parents = commit.get("parent_ids") if isinstance(commit, dict) else None
    return [str(parent) for parent in parents] if isinstance(parents, list) else None


class GitLabHTTPClient(BoundedRetryTransport):
    """GitLab REST/GraphQL transport on the shared bounded-retry machine.

    Inherits :class:`~teatree.backends.http_retry.BoundedRetryTransport`'s retry
    loop unchanged (``_RAISE_FOR_STATUS_ON_RETURN`` stays ``False`` — a response
    is handed back raw so status-inspecting callers like ``post_status`` keep
    working; body-returning callers apply ``raise_for_status`` themselves) and
    layers on GitLab's own concerns: token resolution, the TTL response cache,
    offset pagination, uploads, and GraphQL.
    """

    oauth = False

    def __init__(
        self,
        *,
        token: str = "",
        base_url: str = GITLAB_API_URL,
        max_retries: int | None = None,
        backoff_base: float | None = None,
        sleep: SleepFn = time.sleep,
    ) -> None:
        self.token = token or _resolve_token()
        self.base_url = base_url.rstrip("/")
        self._response_cache: dict[str, tuple[float, object]] = {}
        self._timeout = env_float("T3_GITLAB_HTTP_TIMEOUT", _DEFAULT_TIMEOUT_SECONDS)
        self._configure_retry(
            env_prefix="T3_GITLAB_HTTP", max_retries=max_retries, backoff_base=backoff_base, sleep=sleep
        )

    def _get_cached[T](self, cache_key: str, ttl: int) -> T | None:
        """Return the fresh cached value for *cache_key*, or ``None`` when missing/stale.

        The cache is heterogeneous (each ``get_*`` method stores its own return
        shape under a prefixed key), so the stored value is ``object``. The
        caller binds ``T`` at the call site by annotating the receiving local —
        every writer/reader pair for a given key agrees on the shape — which
        confines the unavoidable dynamic hop to this one ``cast`` instead of a
        per-call-site suppression at each of the seven cache-hit returns.
        """
        entry = self._response_cache.get(cache_key)
        if entry is not None and (time.monotonic() - entry[0]) < ttl:
            return cast("T", entry[1])
        return None

    def _set_cached(self, cache_key: str, value: object) -> None:
        self._response_cache[cache_key] = (time.monotonic(), value)

    def _headers(self) -> dict[str, str]:
        from teatree.utils.write_credential import write_credential

        token = write_credential(self.token)
        return {"Authorization": f"Bearer {token}"} if self.oauth else {"PRIVATE-TOKEN": token}

    def _require_token(self) -> None:
        """Raise :class:`BackendResolutionError` when no GitLab credential resolved.

        The fail-loud boundary: a missing token is an outage, never an empty
        result. Surfacing it here keeps a credential gap distinguishable from a
        genuine "the API returned nothing" — the failure mode where a silent
        ``None`` / ``[]`` / ``0`` fed a merge/notify decision as if it were data.
        """
        if not self.token:
            pass_key = overlay_pass_key("gitlab_token")
            if pass_key:
                remedy = f"store the token with `pass insert {pass_key}`"
            else:
                remedy = (
                    "route `gitlab_token_pass_key` with "
                    "`t3 <overlay> config_setting set gitlab_token_pass_key '\"<entry>\"'`, "
                    "then store the token with `pass insert <entry>`"
                )
            msg = (
                "GitLab request attempted with no resolved credential. "
                f"Set GITLAB_TOKEN in the environment or {remedy}."
            )
            raise BackendResolutionError(msg)

    def clear_response_cache(self) -> None:
        self._response_cache.clear()

    def _url(self, endpoint: str) -> str:
        return f"{self.base_url}/{endpoint.lstrip('/')}"

    @staticmethod
    def is_connection_failure(error: Exception) -> bool:
        return isinstance(error, CONNECT_ERRORS)

    def _get(self, endpoint: str, *, timeout: float | None = None) -> httpx.Response:
        # The rule below judges the project the endpoint names, so the server must resolve it to no other route.
        if has_dot_segment(endpoint):
            raise BackendResolutionError(DOT_SEGMENT_REFUSAL)
        row = self._read_declarations()
        project = project_ref_of(endpoint)
        if not project:
            return self._get_unchecked(endpoint, timeout=timeout)
        if project.isdecimal():
            if not row.restricts_reads("gitlab"):
                return self._get_unchecked(endpoint, timeout=timeout)
            project = self._project_path(project, timeout=timeout)
        if reason := RepoAction.READ.refusal(project, forge="gitlab", row=row):
            raise BackendResolutionError(reason)
        return self._get_unchecked(endpoint, timeout=timeout)

    def _project_path(self, project_id: str, *, timeout: float | None = None) -> str:
        response = self._get_unchecked(f"projects/{project_id}", timeout=timeout)
        response.raise_for_status()
        body = response.json()
        path = body.get("path_with_namespace") if isinstance(body, dict) else None
        return path if isinstance(path, str) else ""

    def _filter_collection(self, endpoint: str, items: list[RawMR]) -> list[RawMR]:
        if not _PROJECT_COLLECTION.fullmatch(endpoint.lstrip("/").partition("?")[0]):
            return items
        row = self._read_declarations()
        if not row.restricts_reads("gitlab"):
            return items
        by_id: dict[str, str] = {}

        def project_of(item: RawMR) -> str:
            if isinstance(path := item.get("path_with_namespace"), str):
                return path
            if isinstance(url := item.get("web_url"), str) and (path := project_of_item_url(url)):
                return path
            project_id = str(item.get("project_id") or item.get("target_project_id") or "")
            if not project_id.isdecimal():
                return ""
            if project_id not in by_id:
                by_id[project_id] = self._project_path(project_id)
            return by_id[project_id]

        return [
            item
            for item in items
            if isinstance(item, dict) and allows(project_of(item), RepoAction.READ, forge="gitlab", row=row)
        ]

    @staticmethod
    def _read_declarations() -> DeclaredRow:
        try:
            return readable_declared_row()
        except DeclaredReposError as exc:
            raise BackendResolutionError(str(exc)) from exc

    def _get_unchecked(self, endpoint: str, *, timeout: float | None = None) -> httpx.Response:
        url = self._url(endpoint)
        request_timeout = timeout if timeout is not None else self._timeout

        def attempt() -> httpx.Response:
            return client_for_url(url).get(
                url,
                headers=self._headers(),
                timeout=request_timeout,
            )

        return self._run(attempt, idempotent=True)

    def _post(self, endpoint: str, *, json: object, idempotent: bool = False) -> httpx.Response:
        from teatree.utils.write_credential import SigningSend

        url = self._url(endpoint)

        def send(payload: object) -> httpx.Response:
            def attempt() -> httpx.Response:
                return client_for_url(url).post(url, headers=self._headers(), json=payload, timeout=self._timeout)

            return self._run(attempt, idempotent=idempotent)

        forge_writes = forge_write_hook()
        if forge_writes is None:
            return send(json)
        return forge_writes.write(self, "POST", endpoint, json, SigningSend(send))

    def _put(self, endpoint: str, *, json: object, idempotent: bool = True) -> httpx.Response:
        from teatree.utils.write_credential import SigningSend

        url = self._url(endpoint)

        def send(payload: object) -> httpx.Response:
            def attempt() -> httpx.Response:
                return client_for_url(url).put(url, headers=self._headers(), json=payload, timeout=self._timeout)

            # PUT is idempotent by HTTP semantics — safe to replay on a response-phase
            # failure — but a caller that reconciles a possibly-landed write ITSELF (the
            # §17.4.3 bound merge) opts out, so the replay never races its own recovery.
            return self._run(attempt, idempotent=idempotent)

        forge_writes = forge_write_hook()
        if forge_writes is None:
            return send(json)
        return forge_writes.write(self, "PUT", endpoint, json, SigningSend(send))

    def _delete(self, endpoint: str) -> httpx.Response:
        from teatree.utils.write_credential import SigningSend

        url = self._url(endpoint)

        def send(_payload: object) -> httpx.Response:
            def attempt() -> httpx.Response:
                return client_for_url(url).delete(url, headers=self._headers(), timeout=self._timeout)

            return self._run(attempt, idempotent=True)

        forge_writes = forge_write_hook()
        if forge_writes is None:
            return send(None)
        return forge_writes.write(self, "DELETE", endpoint, None, SigningSend(send))

    @staticmethod
    def _log_write_failure(method: str, endpoint: str, status: int) -> int:
        """Log a warning when a status-returning write failed, then return the status.

        Status-returning helpers (``post_status`` / ``put_status`` / ``delete``)
        hand the raw code back so callers keep their 2xx/non-2xx branching; the
        warning ensures a failed write is never *silently* ignored even when a
        caller drops the return value.
        """
        if status >= _HTTP_ERROR_FLOOR:
            logger.warning("GitLab %s %s failed with HTTP %s", method, endpoint, status)
        return status

    def get_json(self, endpoint: str) -> RawMR | list[RawMR] | None:
        self._require_token()
        response = self._get(endpoint)
        response.raise_for_status()
        body = response.json()
        if isinstance(body, list):
            return self._filter_collection(endpoint, cast("list[RawMR]", body))
        return cast("RawMR", body)

    def commit_parents(self, project: str | int, sha: str) -> list[str] | None:
        """The parent shas of *sha* in *project*, ``None`` when the commit could not be read."""
        ref = project if isinstance(project, int) else quote(project, safe="")
        try:
            commit = self.get_json(f"projects/{ref}/repository/commits/{sha}")
        except (httpx.HTTPError, BackendResolutionError, ValueError) as exc:
            logger.warning("GitLab commit read of %s in %s failed (%s)", sha, project, exc)
            return None
        return parent_ids(commit)

    def get_text(self, endpoint: str) -> str:
        self._require_token()
        response = self._get(endpoint)
        response.raise_for_status()
        return response.text

    def get_json_paginated(
        self, endpoint: str, *, require_list: bool = False, require_complete: bool = False
    ) -> list[RawMR]:
        """Fetch every page through the resolved GitLab identity."""
        self._require_token()
        pages = get_json_pages(self._get, endpoint, require_list=require_list, require_complete=require_complete)
        return self._filter_collection(endpoint, pages)

    def post_json(self, endpoint: str, payload: RawMR | None = None) -> RawMR | None:
        self._require_token()
        response = self._post(endpoint, json=payload or {})
        response.raise_for_status()
        return cast("RawMR", response.json())

    def post_response(self, endpoint: str, payload: Mapping[str, object] | None = None) -> httpx.Response:
        """The raw, non-idempotent POST response, status and body, for a caller that classifies both."""
        self._require_token()
        return self._post(endpoint, json=dict(payload) if payload else {})

    def post_status(self, endpoint: str, payload: Mapping[str, object] | None = None) -> int:
        self._require_token()
        response = self._post(endpoint, json=dict(payload) if payload else {})
        return self._log_write_failure("POST", endpoint, response.status_code)

    def put_json(self, endpoint: str, payload: RawMR | None = None) -> RawMR | None:
        self._require_token()
        response = self._put(endpoint, json=payload or {})
        response.raise_for_status()
        return cast("RawMR", response.json())

    def put_response(
        self,
        endpoint: str,
        payload: Mapping[str, object] | None = None,
        *,
        idempotent: bool = True,
    ) -> httpx.Response:
        """The raw PUT response — status AND body, never ``raise_for_status``-ed.

        ``put_json`` raises on a non-2xx and ``put_status`` discards the body; the
        §17.4.3 bound merge needs BOTH, because core classifies a merge failure
        (head-moved / policy refusal / transient) from the status code and the
        response body together. Pass ``idempotent=False`` for a write whose caller
        reconciles a possibly-landed attempt itself.
        """
        self._require_token()
        return self._put(endpoint, json=dict(payload) if payload else {}, idempotent=idempotent)

    def put_status(self, endpoint: str, payload: Mapping[str, object] | None = None) -> int:
        return self._log_write_failure("PUT", endpoint, self.put_response(endpoint, payload).status_code)

    def delete(self, endpoint: str) -> int:
        self._require_token()
        response = self._delete(endpoint)
        return self._log_write_failure("DELETE", endpoint, response.status_code)

    def upload_file(self, project_id: int, filepath: str) -> RawMR | None:
        self._require_token()

        def send(_payload: object) -> httpx.Response:
            with Path(filepath).open("rb") as f:
                url = self._url(f"projects/{project_id}/uploads")
                return client_for_url(url).upload(
                    url,
                    headers=self._headers(),
                    files={"file": (Path(filepath).name, f)},
                    timeout=_UPLOAD_TIMEOUT_SECONDS,
                )

        forge_writes = forge_write_hook()
        if forge_writes is None:
            response = send(None)
        else:
            response = forge_writes.write(self, "POST", f"projects/{project_id}/uploads", Path(filepath), send)
        response.raise_for_status()
        return cast("RawMR", response.json())

    def fetch_upload(self, project_id: int, secret: str, filename: str) -> tuple[int, bytes]:
        """Fetch an uploaded file's bytes through the token-authenticated API route.

        The web upload-serving routes (``/uploads/<secret>/<file>`` and the
        ``/-/project/<id>/uploads/...`` form a rendered note's ``<img>``/``<video>``
        points at) reject a ``PRIVATE-TOKEN`` — they require a browser session
        cookie (a token request 302s to sign-in or 404s). The API route
        ``GET /projects/:id/uploads/:secret/:filename`` (GitLab 16.6+) is the
        only token-authenticated way to confirm an upload resolves. Returns the
        HTTP status and the response body so the caller can assert ``200`` and
        magic-byte-check the content (GitLab serves every upload as
        ``application/octet-stream``, so the content-type header proves nothing).
        Raises :class:`BackendResolutionError` when no token resolved.
        """
        self._require_token()
        response = self._get(f"projects/{project_id}/uploads/{secret}/{filename}", timeout=_UPLOAD_TIMEOUT_SECONDS)
        return response.status_code, response.content

    def graphql(
        self,
        query: str,
        variables: RawMR | None = None,
        *,
        work_item: WorkItemRef | None = None,
        parent: WorkItemRef | None = None,
    ) -> RawMR | None:
        self._require_token()
        is_mutation = _GRAPHQL_MUTATION.search(_GRAPHQL_COMMENT_OR_STRING.sub(" ", query)) is not None
        if not is_mutation:
            row = self._read_declarations()
            project = (variables or {}).get("projectPath")
            if isinstance(project, str) and (refusal := RepoAction.READ.refusal(project, forge="gitlab", row=row)):
                raise BackendResolutionError(refusal)
        graphql_url = self.base_url.replace("/api/v4", "/api/graphql")

        def attempt() -> httpx.Response:
            return client_for_url(graphql_url).post(
                graphql_url,
                headers=self._headers(),
                json={"query": query, "variables": variables or {}},
                timeout=self._timeout,
            )

        forge_writes = forge_write_hook(unreadable="the mutation cannot be vetted") if is_mutation else None

        # A GraphQL POST can carry a mutation, so it is treated as non-idempotent
        # (never replayed on a response-phase failure); a transport-level connect
        # failure is still safely retried.
        if forge_writes is not None:
            endpoint = work_item.mutation_endpoint(query, variables or {}, parent) if work_item else "graphql"
            response = forge_writes.write(
                self, "GRAPHQL", endpoint, None, lambda _payload: self._run(attempt, idempotent=False)
            )
        else:
            response = self._run(attempt, idempotent=False)
        response.raise_for_status()
        return cast("RawMR", response.json())


def get_json_pages(
    get_page: "Callable[[str], httpx.Response]",
    endpoint: str,
    *,
    require_list: bool = False,
    require_complete: bool = False,
) -> list["RawMR"]:
    """Follow each offset, rejecting unreadable pages and cursors in strict mode.

    With *require_complete*, the pagination headers must agree with the listing and confirm its end.
    """
    totals = PageTotals() if require_complete else None
    require_list = require_list or require_complete
    sep = "&" if "?" in endpoint else "?"
    items: list[RawMR] = []
    page = 1
    for _ in range(_MAX_PAGES):
        response = get_page(f"{endpoint.lstrip('/')}{sep}page={page}")
        response.raise_for_status()
        body = response.json()
        if not isinstance(body, list):
            if require_list:
                msg = f"GitLab {endpoint} returned a non-list page"
                raise TypeError(msg)
            break
        items.extend(cast("list[RawMR]", body))
        next_header = response.headers.get("x-next-page", "")
        next_page = _parse_next_page(next_header)
        if require_list and next_header.strip() and next_page != page + 1:
            msg = f"GitLab {endpoint} returned an invalid pagination cursor"
            raise ValueError(msg)
        if totals is not None:
            totals.verify(response, page=page, received=len(items), next_page=next_page)
        if next_page is None:
            break
        page = next_page
    else:
        if require_list:
            msg = f"GitLab {endpoint} exceeded the pagination limit"
            raise ValueError(msg)
        logger.warning("GitLab pagination hit the %s-page cap for %s — result may be truncated", _MAX_PAGES, endpoint)
    return items


def _parse_next_page(raw: str) -> int | None:
    """The next page number from an ``x-next-page`` header, or ``None`` to stop.

    GitLab sends an empty header on the last page; a malformed non-numeric
    value (which ``int()`` would crash on) is treated as "no further page"
    and logged, so a broken header ends pagination cleanly rather than
    raising mid-walk.
    """
    raw = raw.strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        logger.warning("GitLab returned a non-numeric x-next-page header %r — stopping pagination", raw)
        return None
