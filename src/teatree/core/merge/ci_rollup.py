"""Forge transport resolution + CI/pipeline verdict classification (GitLab pipelines, GitHub required checks).

The lowest layer of the ``core/merge`` package: ``_code_host_for`` resolves the
merge-transport backend via ``core.backend_registry`` (core never imports
``teatree.backends`` — the §17.6.2 ``core ↛ backends`` edge), and the three thin
``fetch_*`` delegators plus the rollup/pipeline classifiers live here so that
both ``pr_slug_resolution`` (which probes live head SHAs) and ``execution``
(which re-checks CI at merge time) depend DOWN on this module — the §1993 cut
that keeps the intra-package DAG acyclic under ``forbid_circular_dependencies``.
"""

import logging
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.core.exceptions import ImproperlyConfigured

from teatree.core.backend_protocols import (
    BackendResolutionError,
    DraftState,
    PrMergeState,
    PrMessage,
    RawAPIDict,
    changed_paths_unavailable,
    rollup_query_failed,
)
from teatree.core.backend_registry import get_backend_provider
from teatree.core.evidence.forge_content import PrContentSnapshot
from teatree.core.forge_host_factory import code_host_for_url, code_host_for_writing
from teatree.core.merge.bound_token import bound_token_for
from teatree.core.merge.github_checks import github_checks_verdict, github_failing_checks
from teatree.core.merge.gitlab_pipeline import GitLabChecks, gitlab_pipeline_checks
from teatree.core.merge.sha_bind import read_at_bound_head
from teatree.core.modelkit.forge_readability import CHECKS_UNREADABLE, LiveHeadRead
from teatree.core.modelkit.gate_verdict import EvidenceUnavailableError
from teatree.core.models import MergeClear
from teatree.core.overlay_loader import get_overlay
from teatree.forge_credentials import ForgeTokenState, resolve_slug_token
from teatree.utils.forge import FORGE_HOSTS, unsupported_forge
from teatree.utils.pr_ref import PrRef

if TYPE_CHECKING:
    from teatree.core.backend_protocols import CodeHostBackend

logger = logging.getLogger(__name__)

_MERGE_HOSTS: ContextVar["dict[str, CodeHostBackend] | None"] = ContextVar("merge_hosts", default=None)


def _code_host_for(host_kind: str, slug: str, *, url: str = "", base_url: str = "") -> "CodeHostBackend":
    """The merge-transport backend for *host_kind*, resolved via the registry.

    Core never imports ``teatree.backends`` (the §17.6.2 ``core ↛ backends``
    edge); it reaches a built backend ONLY through
    :func:`core.backend_registry.get_backend_provider`. When the backends app is
    not installed the provider is the fail-safe ``_UnconfiguredProvider``, whose
    ``build_*`` RAISE a clear ``RuntimeError`` (loud-failure: a merge in an
    unconfigured context fails visibly rather than silently shelling out).
    """
    if host_kind == "github":
        return _github_host(slug)
    if host_kind != "gitlab":
        msg = unsupported_forge(host_kind, "the merge transport", slug)
        raise BackendResolutionError(msg)
    bound = bound_token_for(slug)
    resolution = resolve_slug_token(slug, forge=host_kind, credential=f"{host_kind}_token")
    token = bound or (resolution.token if resolution.state is ForgeTokenState.TOKEN else "")
    if url:
        base_url = _credential_server(url, resolution.overlay_name, holds_a_token=bool(token))
    return get_backend_provider().build_gitlab_host(token=token, base_url=base_url)


def _github_host(slug: str) -> "CodeHostBackend":
    url = f"https://{FORGE_HOSTS['github']}/{slug}"
    merging = _MERGE_HOSTS.get()
    if merging is None:
        if (host := code_host_for_url(url)) is None:
            msg = f"no GitHub login can read {slug!r}: no bot token, and no app token reads it"
            raise BackendResolutionError(msg)
        return host
    if slug not in merging:
        if (host := code_host_for_writing(url, action="merge")) is None:
            msg = f"no GitHub login can merge on {slug!r}: no bot token, and the identity ladder picked no person"
            raise BackendResolutionError(msg)
        merging[slug] = host
    return merging[slug]


@contextmanager
def acting_to_merge() -> Generator[None]:
    """Every GitHub host the merge attempt resolves is the login that may merge there, picked once per repository.

    The ladder's pick records a grant, so only a merge asks it; a read on any other path never does.
    """
    reset = _MERGE_HOSTS.set({})
    try:
        yield
    finally:
        _MERGE_HOSTS.reset(reset)


def _credential_server(url: str, overlay_name: str, *, holds_a_token: bool) -> str:
    """The GitLab server configured for the credential's overlay, once *url* is a plain https address on it."""
    from teatree.utils.forge_server import UntrustedForgeHostError, configured_server

    if not overlay_name or not holds_a_token:
        msg = f"the request {url} is not read: no overlay owning its repository resolves a credential"
        raise BackendResolutionError(msg)
    try:
        return configured_server(url, get_overlay(overlay_name).config.gitlab_url)
    except (UntrustedForgeHostError, ImproperlyConfigured) as exc:
        msg = f"the request {url} is not read: {exc}"
        raise BackendResolutionError(msg) from exc


@dataclass(frozen=True, slots=True)
class CodeHostQuery:
    """Every §17.4.3 live-forge read for ONE PR/MR, bound to a resolved backend.

    Holds the :class:`PrRef` (slug + pr_id + host_kind) and the registry-resolved
    :class:`CodeHostBackend` so a caller that makes several reads about the same
    PR — the keystone re-checks the head SHA, draft state, and required checks in
    one pass — resolves the transport ONCE instead of re-calling
    :func:`_code_host_for` per read. Build with :meth:`for_ref`; the classifier
    functions (:func:`classify_required_rollup`, :func:`failing_required_names`)
    stay module-level because they are pure over already-fetched rollup data.
    """

    ref: PrRef
    backend: "CodeHostBackend"

    @classmethod
    def for_ref(cls, ref: PrRef, *, url: str = "", base_url: str = "") -> "CodeHostQuery":
        """Bind a query for *ref*, resolving the merge-transport backend once.

        A GitLab request given by its *url* is read only on the server configured for the credential that reads it;
        *base_url* is the caller's own configured server and is used as given.
        """
        backend = _code_host_for(ref.host_kind, ref.slug, url=url, base_url=base_url)
        return cls(ref=ref, backend=backend)

    def rebound_to(self, slug: str) -> "CodeHostQuery":
        """A sibling query for the same PR number on a different repo *slug*.

        Reuses the already-resolved backend (same ``host_kind``) so the cross-repo
        probe does not re-resolve the transport per candidate repo.
        """
        rebound = PrRef(slug=slug, pr_id=self.ref.pr_id, host_kind=self.ref.host_kind)
        return CodeHostQuery(ref=rebound, backend=self.backend)

    def live_head_read(self) -> LiveHeadRead:
        """The step-2 head read, with UNREADABLE kept distinct from an empty answer.

        An unreadable forge named no head AT ALL — a different fact from a head that
        moved, and the one a reporting caller must tell apart before it cries "stale".
        """
        return LiveHeadRead.of(self.backend.fetch_live_head_sha(slug=self.ref.slug, pr_id=self.ref.pr_id))

    def live_head_sha(self) -> str:
        """The PR/MR's current head SHA from the forge (never a branch ref) — §17.4.3 step 2.

        ``""`` for an UNREADABLE read as well as an empty one, so every fail-closed gate
        keeps refusing on a falsy sha and the sentinel never arrives as a truthy oid.
        """
        return self.live_head_read().sha

    def pr_content_snapshot(self) -> PrContentSnapshot:
        return self.backend.fetch_pr_content_snapshot(slug=self.ref.slug, pr_id=self.ref.pr_id)

    def pr_merge_state(self) -> PrMergeState:
        """Whether the PR/MR is already merged, and at which commit — §928 reconciliation.

        A lost post-hook (process kill / DB lock / rollback between
        :func:`execute_bound_merge` and :func:`record_merge_and_advance`) leaves
        the PR merged on the forge while the CLEAR is still unconsumed and the FSM
        has not advanced. The retry must detect "already merged by us" and run the
        post hook idempotently rather than re-issuing the irreversible merge (which
        GitLab refuses with 405 / 406 — a permanent brick) or failing the SHA
        precondition forever. The backend returns an empty state on any forge error
        so the caller falls through to the normal (fail-closed) precondition path,
        and normalises the state to the uppercase ``"MERGED"`` ``PrMergeState.is_merged`` reads.
        """
        return self.backend.fetch_pr_merge_state(slug=self.ref.slug, pr_id=self.ref.pr_id)

    def pr_draft_state(self) -> DraftState:
        """Tri-state draft flag — §17.4.3 step 4.

        ``UNKNOWN`` when the forge did not answer; the step-4 gate holds the merge
        on it, like every other indeterminate keystone input.
        """
        return self.backend.fetch_pr_draft_state(slug=self.ref.slug, pr_id=self.ref.pr_id)

    def pr_same_repo(self) -> bool | None:
        """Tri-state head-branch provenance — the §17.4.3 fork gate input.

        ``True`` = same-repo head (trusted), ``False`` = fork / cross-repo (holds for
        human approval), ``None`` = the forge did not report it so the provenance gate
        fails closed to the author check.
        """
        return self.backend.fetch_pr_same_repo(slug=self.ref.slug, pr_id=self.ref.pr_id)

    def pr_web_url(self) -> str:
        """The web address the forge names for the PR/MR (``""`` when it did not answer): where a bare slug lives."""
        message = self.pr_message()
        return message.url if message is not None else ""

    def pr_changed_paths(self) -> list[str]:
        """The PR/MR's changed file paths — feeds the path-based substrate detector.

        A forge error degrades to an empty list — the path detector is an ADD-ON to
        the recorded ``blast_class`` label (it can only widen substrate, never
        narrow it), so a missing diff never weakens the existing label-based gate.
        """
        return self.backend.fetch_pr_changed_paths(slug=self.ref.slug, pr_id=self.ref.pr_id)

    def pr_message(self) -> PrMessage | None:
        """The PR/MR title and body a merge publishes; ``None`` when the forge did not answer."""
        return self.backend.fetch_pr_message(slug=self.ref.slug, pr_id=self.ref.pr_id)

    def required_checks_status(self, *, head_sha: str | None = None) -> str:
        """Live required-checks verdict for the PR/MR head — §17.4.3 step 3.

        Evaluated against the forge's live state at merge time (the authoritative
        set), NOT the ``gh_verify_result`` snapshot saved on the CLEAR. Returns
        ``"green"`` only when the head pipeline concluded successfully; ``"pending"``
        while it is still running or has not reported; ``"unreadable"`` when the
        forge could not be read at all; else ``"failed"``.

        The backend returns the RAW pipeline entries; core does the verdict
        classification here so the §17.4.3 ``green``/``pending``/``failed``
        semantics stay in one place. A rollup query failure surfaces as the
        :data:`ROLLUP_QUERY_FAILED` sentinel → ``unreadable``, refused at every gate
        exactly as ``failed`` is (:data:`REFUSING_CHECK_VERDICTS`) — same posture, a
        word an operator can act on.

        GitLab gates on the head pipeline's overall status (which aggregates the
        required jobs server-side); it needs the head SHA to pick the right
        (non-merge-train) pipeline, fetched via :meth:`live_head_sha`. GitHub's backend
        scopes the rollup to the base branch's required contexts (rules and protection
        union, Actions runs on a plan without protection); :func:`github_checks_verdict` reads it.
        """
        return self.required_checks(head_sha=head_sha)[0]

    def required_checks(self, *, head_sha: str | None = None) -> tuple[str, frozenset[str]]:
        """:meth:`required_checks_status`'s verdict from one rollup read, with the failing GitHub checks' names.

        GitLab names none: its verdict is the head pipeline's as a whole.
        """
        if self.ref.host_kind == "gitlab":
            return self.gitlab_checks(head_sha=head_sha).status, frozenset()
        try:
            rollup = (
                self._rollup() if head_sha is None else read_at_bound_head(head_sha, self.live_head_sha, self._rollup)
            )
        except EvidenceUnavailableError:
            return CHECKS_UNREADABLE, frozenset()
        if rollup_query_failed(rollup):
            return CHECKS_UNREADABLE, frozenset()
        return github_checks_verdict(rollup), github_failing_checks(rollup)

    def _rollup(self) -> list[RawAPIDict]:
        return self.backend.fetch_required_checks_rollup(slug=self.ref.slug, pr_id=self.ref.pr_id)

    def gitlab_checks(self, *, head_sha: str | None = None) -> GitLabChecks:
        rollup = self.backend.fetch_required_checks_rollup(slug=self.ref.slug, pr_id=self.ref.pr_id)
        return gitlab_pipeline_checks(
            rollup,
            head_sha=self.live_head_sha() if head_sha is None else head_sha,
            slug=self.ref.slug,
            pr_id=self.ref.pr_id,
        )


def attach_touched_paths(clear: object, query: CodeHostQuery) -> None:
    """Populate ``clear.touched_paths`` from the forge's live changed-file list.

    A non-``MergeClear`` *clear* (the gate handles that refusal) is a no-op. When the
    changed-path list cannot be read to completion — a forge error (exception), the
    ``CHANGED_PATHS_UNAVAILABLE`` sentinel from a truncated/paginated diff, or an EMPTY
    list — the diff can no longer be PROVEN non-substrate, so
    ``substrate_paths_indeterminate`` is set and ``is_substrate()`` fails CLOSED (holds
    the merge). A complete list populates ``touched_paths`` for the path detector and
    clears the indeterminate flag.

    An empty list is a read failure, not a confirmed non-substrate diff: a real open PR
    always changes at least one file, so ``[]`` means the fetch returned nothing usable
    (a rate-limited 200 with an empty array, a response-shape change, a token whose
    scope yields no files). The solo sibling
    (:func:`~teatree.loop.scanners.pr_sweep_substrate.pr_diff_is_substrate`) already
    holds on it; both paths read the same rule so they cannot disagree on one diff.
    """
    if not isinstance(clear, MergeClear):
        return
    try:
        paths = query.pr_changed_paths()
    except Exception:  # noqa: BLE001 — a diff-fetch failure must never wedge the merge gate.
        logger.warning(
            "ci_rollup: changed-paths fetch failed for %s#%s — holding as substrate (fail closed)",
            query.ref.slug,
            query.ref.pr_id,
        )
        clear.substrate_paths_indeterminate = True
        return
    if not paths or changed_paths_unavailable(paths):
        logger.warning(
            "ci_rollup: empty/truncated changed-paths list for %s#%s — holding as substrate (fail closed)",
            query.ref.slug,
            query.ref.pr_id,
        )
        clear.substrate_paths_indeterminate = True
        return
    clear.touched_paths = tuple(paths)
    clear.substrate_paths_indeterminate = False
