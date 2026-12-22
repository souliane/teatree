"""The durable e2e work-item recipe stored under ``Ticket.extra['e2e_recipe']``."""

from typing import TypedDict


class E2ERepoEntrySerialized(TypedDict, total=False):
    repo: str
    branch: str
    last_green_sha: str


class E2ELastRunSerialized(TypedDict, total=False):
    result: str
    summary: str
    timestamp: str
    per_repo_shas: dict[str, str]
    # The environment the run executed against: ``"local"`` (teatree-managed
    # on-disk stack), ``"stack"`` (overlay-declared remote local stack), or a
    # deployed target such as ``"dev"`` / ``"qa"``. The DoD gate
    # requires a *local* green run before a UI-visible ticket may ship — a
    # dev-after-merge run does not satisfy it. Absent on rows recorded before
    # older rows; the gate treats a missing env conservatively as not-local.
    env: str
    # Run provenance for vanilla-spec suites: the exact spec path that
    # ran and the overlay-resolved manifest entry id (e.g. a CI lane). Recorded
    # so a run is reproducible from the DB record alone after the workspace is
    # cleaned. Overlay-agnostic plain strings — core never parses them; an
    # overlay with no per-spec manifest leaves both absent. Empty values are
    # dropped rather than stored, so a run with no spec context is
    # indistinguishable from an earlier row.
    spec_path: str
    manifest_entry: str
    # The out-of-repo artifacts root the runner exported as
    # ``T3_E2E_ARTIFACTS_DIR`` for this run. Recorded so
    # ``write-test-plan --from-seams`` can default the artifacts dir to
    # the run's after the workspace is cleaned, instead of the overlay
    # re-deriving it. Absent on rows recorded before the runner owned the path.
    artifacts_dir: str


class E2ERecipeSerialized(TypedDict, total=False):
    """Durable e2e work-item recipe stored under ``Ticket.extra['e2e_recipe']``.

    Keyed by the work item (the Ticket's ``issue_url`` natural key), this is
    the DB-durable provisioning recipe + last-run provenance:
    ``t3 <overlay> e2e run <work-item>``. The teatree DB is the system of
    record — if lost, a baseline is re-established by running against
    current ``origin/main``.
    """

    repos: list[E2ERepoEntrySerialized]
    last_run: E2ELastRunSerialized
