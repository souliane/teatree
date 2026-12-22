import logging
from dataclasses import dataclass
from urllib.parse import quote

import httpx

from teatree.backends.gitlab.http_client import GitLabHTTPClient
from teatree.core.review.gitlab_head_pipeline import GitlabPipeline, select_head_pipeline
from teatree.core.review.mr_ci_state import (
    CI_DEFINITION_FIELD,
    NO_CI_DEFINED,
    PIPELINE_NOT_CREATED,
    without_pipeline_evidence,
)
from teatree.forge_client.trusted_forge import UntrustedForgeHostError, trusted_forge_base
from teatree.forge_credentials import ForgeTokenState, resolve_url_token
from teatree.types import RawAPIDict, ScannerError, ScannerErrorClass
from teatree.url_classify import pr_ref

logger = logging.getLogger(__name__)

DEFAULT_CI_FILE = ".gitlab-ci.yml"

_STATUS_CLASSES = {
    401: ScannerErrorClass.AUTH,
    403: ScannerErrorClass.AUTH,
    429: ScannerErrorClass.RATE_LIMIT,
}


def read_merge_request(url: str, *, project: str, iid: str, token: str) -> RawAPIDict:
    client = GitLabHTTPClient(token=token, base_url=trusted_forge_base(url))
    try:
        data = client.get_json(f"projects/{quote(project, safe='')}/merge_requests/{iid}")
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        detail = f"GitLab answered HTTP {status} for {url!r}"
        raise _scanner_error(_STATUS_CLASSES.get(status, ScannerErrorClass.UNKNOWN), detail) from exc
    except httpx.HTTPError as exc:
        raise _scanner_error(ScannerErrorClass.NETWORK, f"GitLab read of {url!r} failed: {exc}") from exc
    except ValueError as exc:
        raise _scanner_error(ScannerErrorClass.UNKNOWN, f"GitLab returned non-JSON for {url!r}: {exc}") from exc
    if not isinstance(data, dict):
        raise _scanner_error(ScannerErrorClass.UNKNOWN, f"GitLab returned no merge-request object for {url!r}")
    return data


def _scanner_error(error_class: ScannerErrorClass, detail: str) -> ScannerError:
    return ScannerError(scanner="slack_broadcasts", error_class=error_class, detail=detail)


def _pipeline_on_head(row: RawAPIDict, head: str, *, slug: str, iid: int) -> GitlabPipeline | None:
    pipeline = row.get("head_pipeline")
    if not isinstance(pipeline, dict) or not pipeline.get("status"):
        return None
    return select_head_pipeline([pipeline], head, slug=slug, pr_id=iid)


def with_head_pipeline(listed: RawAPIDict) -> RawAPIDict:
    """Use a listed pipeline on the current GitLab head, or look up the missing evidence once."""
    url = str(listed.get("web_url") or "")
    ref = pr_ref(url)
    if ref is None or ref.host_kind != "gitlab":
        return listed
    head = str(listed.get("sha") or "")
    if _pipeline_on_head(listed, head, slug=ref.slug, iid=ref.pr_id):
        return listed
    unknown = without_pipeline_evidence(listed)
    try:
        trusted_forge_base(url)
    except UntrustedForgeHostError as exc:
        logger.warning("the host of %s is not the configured forge (%s), so its CI stays unknown", url, exc.reason)
        return unknown
    resolution = resolve_url_token(url, credential="gitlab_token")
    if resolution.state is not ForgeTokenState.TOKEN:
        return unknown
    try:
        detail = read_merge_request(url, project=ref.slug, iid=str(ref.pr_id), token=resolution.token)
    except ScannerError:
        logger.warning("cannot read the pipeline of %s, so its CI stays unknown", url, exc_info=True)
        return unknown
    client = GitLabHTTPClient(token=resolution.token, base_url=trusted_forge_base(url))
    definition = CiDefinition(url, ref.slug, client)
    return _enriched_at_head(unknown, detail, head, definition=definition, iid=ref.pr_id)


def _enriched_at_head(
    unknown: RawAPIDict, detail: RawAPIDict, head: str, *, definition: "CiDefinition", iid: int
) -> RawAPIDict:
    current = detail.get("sha")
    if not isinstance(current, str) or not current.strip() or (head and current != head):
        return unknown
    enriched = {**unknown, "sha": current}
    if "source_project_id" in detail:
        enriched["source_project_id"] = detail["source_project_id"]
    if "head_pipeline" in detail and detail["head_pipeline"] is None:
        enriched["head_pipeline"] = None
        if ci := definition.at(detail, current):
            enriched[CI_DEFINITION_FIELD] = ci
    elif pipeline := _pipeline_on_head(detail, current, slug=definition.project, iid=iid):
        enriched["head_pipeline"] = pipeline
    return enriched


@dataclass(frozen=True, slots=True)
class CiDefinition:
    """Whether a head the forge shows no pipeline for has CI to run: it waits for one, or has nothing to wait for."""

    url: str
    project: str
    client: GitLabHTTPClient

    @property
    def _project_path(self) -> str:
        return f"projects/{quote(self.project, safe='')}"

    def at(self, detail: RawAPIDict, head: str) -> str:
        """:data:`NO_CI_DEFINED` or :data:`PIPELINE_NOT_CREATED`; ``""`` whenever the forge cannot tell them apart."""
        if detail.get("source_project_id") != detail.get("target_project_id") or (settings := self._settings()) is None:
            return ""
        if (decided := self._decided_by(settings)) is not None:
            return decided
        exists = self._file_exists(str(settings["ci_config_path"] or DEFAULT_CI_FILE), head)
        return "" if exists is None else (PIPELINE_NOT_CREATED if exists else NO_CI_DEFINED)

    @staticmethod
    def _decided_by(settings: RawAPIDict) -> str | None:
        """What the project settings alone decide; ``None`` when the CI file at the head must be read."""
        if settings.get("builds_access_level") == "disabled":
            return NO_CI_DEFINED
        if not {"ci_config_path", "auto_devops_enabled"} <= settings.keys():
            return ""
        ci_file = str(settings["ci_config_path"] or DEFAULT_CI_FILE)
        if settings["auto_devops_enabled"] is not False or "@" in ci_file or "://" in ci_file:
            return PIPELINE_NOT_CREATED
        return None

    def _settings(self) -> RawAPIDict | None:
        try:
            answer = self.client.get_json(self._project_path)
        except (httpx.HTTPError, ValueError):
            logger.warning("cannot read the CI settings behind %s, so whether its head waits stays unknown", self.url)
            return None
        return answer if isinstance(answer, dict) else None

    def _file_exists(self, ci_file: str, head: str) -> bool | None:
        endpoint = f"{self._project_path}/repository/files/{quote(ci_file, safe='')}?ref={quote(head, safe='')}"
        try:
            self.client.get_json(endpoint)
        except httpx.HTTPStatusError as refused:
            if refused.response.status_code == httpx.codes.NOT_FOUND:
                return False
            logger.warning("cannot read %s at the head of %s, so whether it waits stays unknown", ci_file, self.url)
            return None
        except (httpx.HTTPError, ValueError):
            logger.warning("cannot read %s at the head of %s, so whether it waits stays unknown", ci_file, self.url)
            return None
        return True
