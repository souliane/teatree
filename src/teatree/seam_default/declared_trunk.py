"""The invariant on ``RepoSpec.default_branch``: a declared trunk must exist.

``default_branch`` is a LOCAL declaration — teatree's own name for a repo's
trunk — and the ``target_is_default_branch`` merge rule treats it
as the SINGLE permitted target for a merge request. That singleton is what
makes a wrong value catastrophic rather than merely untidy: a declared trunk
naming a branch nobody can merge into blocks and escalates EVERY merge request
on that repo, and the block quotes a branch name that does not exist, so the
reason reads like a mistake on the merge request rather than on this table.

The usual way in: a trunk is set to an in-flight topic branch such as
``chore/tidy-imports``; that branch merges into ``main`` and is deleted, the
declaration is never moved back, and every open merge request on the repo, all
of them targeting ``main``, stops being auto-mergeable without anyone noticing.

The capability the divergence exercised is real and is retained: this field is
OUR declaration, not a mirror of ``origin/HEAD``, and it may name a branch the
forge does not call its default. What is forbidden is naming a branch that does
not exist at all. Divergence is a choice; a dangling reference is a defect.

Two layers.

:func:`topic_shaped_declared_trunks` is offline and deterministic. Every legitimate trunk in the table is a single
path segment (``main``, ``master``, ``development``); a branch carrying a ``<type>/`` namespace segment is a TOPIC
branch, created for one change and deleted when it merges, so declaring one as a permanent trunk is dangling by
construction. No forge is needed to know that.

:func:`dangling_declared_trunks` is the literal invariant. It takes the existence probe as an argument so the same
implementation serves a test with a fake probe and a run against the forge with :func:`forge_branch_exists`, which
shells out to ``glab`` (the only sanctioned GitLab transport here). The table is instance data, so a test run never
sees an instance's own rows: a single-segment trunk renamed on the forge is found only by running the probe on the
instance.

Both report a ``{repo_name: declared_trunk}`` mapping of VIOLATIONS, so an empty
result means the invariant holds and a caller cannot mistake a failed run for a
clean one.
"""

import subprocess  # noqa: S404 — `glab` is the only sanctioned GitLab transport here; spawning it IS the probe
from collections.abc import Callable, Iterable
from urllib.parse import quote

from teatree.seam_default.repos import RepoSpec, declared_repos

#: Probes whether a spec's declared trunk resolves on the forge. Injected so the
#: pure invariant below never shells out on its own.
type BranchExists = Callable[[RepoSpec], bool]

#: How long a single ``glab`` branch probe may take before it is treated as
#: unanswered. A probe that hangs must not wedge the lane that calls it.
_PROBE_TIMEOUT_SECONDS = 30


def topic_shaped_declared_trunks(specs: Iterable[RepoSpec] | None = None) -> dict[str, str]:
    """Return ``{repo: trunk}`` for every declared trunk shaped like a topic branch.

    A trunk is a single path segment. Anything carrying a ``/`` is a topic
    branch under a ``<type>/`` namespace — deleted on merge, so it cannot be a
    repo's permanent trunk.
    """
    declared = declared_repos().specs if specs is None else specs
    return {spec.name: spec.default_branch for spec in declared if "/" in spec.default_branch}


def dangling_declared_trunks(
    branch_exists: BranchExists,
    specs: Iterable[RepoSpec] | None = None,
) -> dict[str, str]:
    """Return ``{repo: trunk}`` for every declared trunk the probe cannot resolve."""
    declared = declared_repos().specs if specs is None else specs
    return {spec.name: spec.default_branch for spec in declared if not branch_exists(spec)}


def forge_branch_exists(spec: RepoSpec) -> bool:
    """Whether ``spec.default_branch`` resolves on the forge, probed via ``glab``.

    Raises rather than returning ``False`` when ``glab`` itself cannot answer —
    a transport failure is not evidence that a branch is absent, and reporting
    one as the other would manufacture a violation on every offline run.
    """
    project = quote(spec.project_path, safe="")
    branch = quote(spec.default_branch, safe="")
    probe = subprocess.run(  # noqa: S603 — no shell, and every argv element is a literal or a URL-quoted spec field
        ["glab", "api", f"projects/{project}/repository/branches/{branch}"],  # noqa: S607 — `glab` from PATH: the operator's own install, wherever it sits
        capture_output=True,
        text=True,
        timeout=_PROBE_TIMEOUT_SECONDS,
        check=False,
    )
    if probe.returncode == 0:
        return True
    if "404" in probe.stderr or "404" in probe.stdout:
        return False
    msg = f"glab could not answer whether {spec.name}'s trunk {spec.default_branch!r} exists: {probe.stderr.strip()}"
    raise RuntimeError(msg)
