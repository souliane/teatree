"""Default-branch CI verdict: is the default branch's CI explicitly green?

:class:`MainCiStatus` is the injectable Protocol its callers depend on. Both forge readers are
keyed on the SHA the pull would land on: :class:`GitLabMainCiStatus` reads its gating
pipeline, :class:`GitHubMainCiStatus` its checks scoped to the default branch's required
contexts. :class:`ForgeMainCiStatus` routes each clone by its own ``origin`` and keeps the
fail-closed ``unknown`` for any other forge.

An unresolvable slug, an HTTP error, an offline machine, a missing token, a commit no
gating pipeline or check ran on, or an origin on no known forge all classify as ``unknown`` — and
``unknown`` is never read as green. It is also a REFUSAL the operator must see rather
than wait out: unlike red or pending it does not clear on its own.
"""

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Protocol, TypedDict, cast, runtime_checkable
from urllib.parse import quote, urlencode

import httpx

from teatree.backends.github.merge_checks import required_commit_rollup
from teatree.backends.github.replay_reads import read_token
from teatree.backends.gitlab.ci import GATING_PIPELINE_SOURCES
from teatree.backends.gitlab.overlay_api import gitlab_api_for
from teatree.core.backend_protocols import ROLLUP_QUERY_FAILED
from teatree.core.merge.github_checks import github_checks_verdict
from teatree.forge_credentials import ForgeTokenState, resolve_repo_token
from teatree.utils import git
from teatree.utils.forge import forge_from_remote
from teatree.utils.git_default_branch import default_branch_or_empty
from teatree.utils.run import run_allowed_to_fail


class CiVerdict(Enum):
    GREEN = "green"
    RED = "red"
    PENDING = "pending"
    UNKNOWN = "unknown"


@runtime_checkable
class MainCiStatus(Protocol):
    def verdict(self, *, repo: Path) -> CiVerdict: ...  # pragma: no branch


class _GitlabPipeline(TypedDict, total=False):
    id: object
    source: object
    status: object


class GitLabMainCiStatus:
    """HTTP-backed :class:`MainCiStatus` for the commit a pull would land on.

    GitLab has no per-commit check-run rollup, so the unit is the pipeline. The query is
    keyed on both the default branch and its observed SHA. Another ref can run different
    checks on the same commit, and the branch may advance before GitLab answers.

    The project path comes from the clone's origin remote and is encoded in full.
    """

    @staticmethod
    def verdict(*, repo: Path) -> CiVerdict:
        branch, sha = _upstream_target(repo)
        if not sha:
            return CiVerdict.UNKNOWN
        pipelines = _gitlab_pipelines(repo=repo, branch=branch, sha=sha)
        if pipelines is None:
            return CiVerdict.UNKNOWN
        return _classify_pipelines(pipelines)


class GitHubMainCiStatus:
    """The checks of the commit a pull would land on, scoped as a pull request's merge is to the required contexts.

    Read with the overlay's routed GitHub token, else the App's published read token; neither is ``unknown``.
    """

    @staticmethod
    def verdict(*, repo: Path) -> CiVerdict:
        branch, sha = _upstream_target(repo)
        slug = git.remote_slug(repo=str(repo))
        resolution = resolve_repo_token(str(repo), credential="github_token")
        routed = resolution.token if resolution.state is ForgeTokenState.TOKEN else ""
        if not sha or slug.count("/") != 1 or not (token := read_token(slug, bot_token=routed)):
            return CiVerdict.UNKNOWN
        rollup = required_commit_rollup(slug, branch, sha, token=token)
        if ROLLUP_QUERY_FAILED in rollup:
            return CiVerdict.UNKNOWN
        return _CHECKS_VERDICT[github_checks_verdict(rollup)]


@dataclass(frozen=True, slots=True)
class ForgeMainCiStatus:
    """Route each clone to the verdict source its own ``origin`` names; any other is ``UNKNOWN`` (fail closed)."""

    github: MainCiStatus = field(default_factory=GitHubMainCiStatus)
    gitlab: MainCiStatus = field(default_factory=GitLabMainCiStatus)

    def verdict(self, *, repo: Path) -> CiVerdict:
        forge = forge_from_remote(git.remote_url(repo=str(repo)))
        source = {"github": self.github, "gitlab": self.gitlab}.get(forge)
        return source.verdict(repo=repo) if source is not None else CiVerdict.UNKNOWN


def _upstream_target(repo: Path) -> tuple[str, str]:
    """The default branch and the SHA its local remote-tracking ref holds."""
    branch = default_branch_or_empty(str(repo)) or "main"
    result = run_allowed_to_fail(
        ["git", "rev-parse", f"origin/{branch}"],
        cwd=repo,
        expected_codes=None,
    )
    return branch, result.stdout.strip() if result.returncode == 0 else ""


def _gitlab_pipelines(*, repo: Path, branch: str, sha: str) -> list[_GitlabPipeline] | None:
    resolution = resolve_repo_token(str(repo), credential="gitlab_token")
    if resolution.state is not ForgeTokenState.TOKEN:
        return None
    project = git.remote_slug(repo=str(repo))
    if not project:
        return None
    query = urlencode({"ref": branch, "sha": sha, "per_page": 100})
    endpoint = f"projects/{quote(project, safe='')}/pipelines?{query}"
    try:
        payload = gitlab_api_for(resolution).get_json_paginated(endpoint, require_list=True)
    except (httpx.HTTPError, TypeError, ValueError):
        return None
    return [cast("_GitlabPipeline", entry) for entry in payload if isinstance(entry, dict)]


def _classify_pipelines(pipelines: list[_GitlabPipeline]) -> CiVerdict:
    """Classify the newest GATING pipeline; no gating pipeline is ``unknown``, never green."""
    from teatree.core.merge.gitlab_pipeline import classify_gitlab_pipeline

    gating = [p for p in pipelines if str(p.get("source") or "") in GATING_PIPELINE_SOURCES]
    if not gating:
        return CiVerdict.UNKNOWN
    newest = max(gating, key=lambda p: _as_int(p.get("id")))
    return _PIPELINE_VERDICT[classify_gitlab_pipeline(str(newest.get("status") or ""))]


def _as_int(value: object) -> int:
    return value if isinstance(value, int) else 0


_PIPELINE_VERDICT: dict[str, CiVerdict] = {
    "green": CiVerdict.GREEN,
    "pending": CiVerdict.PENDING,
    "skipped": CiVerdict.GREEN,
    "failed": CiVerdict.RED,
}


_CHECKS_VERDICT: dict[str, CiVerdict] = {
    "green": CiVerdict.GREEN,
    "pending": CiVerdict.PENDING,
    "failed": CiVerdict.RED,
}


__all__ = ["CiVerdict", "ForgeMainCiStatus", "GitHubMainCiStatus", "GitLabMainCiStatus", "MainCiStatus"]
