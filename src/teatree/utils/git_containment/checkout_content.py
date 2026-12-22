"""What a checkout names is never started by the control plane where runs write the checkouts: it is refused here.

Installing, building, migrating, serving, testing or cleaning up a checkout runs its own scripts, compose files,
package manifests or hooks. Where the checkouts are contained (``in_control_plane``), a run can rewrite those, so
a role that holds the factory's credentials refuses to start them; a run does that work in its own pod.
"""

import sysconfig
from enum import StrEnum
from pathlib import Path
from typing import Final

from teatree.deploy_roles import in_control_plane
from teatree.path_helpers import PathHelpers
from teatree.paths import teatree_source_root

REFUSAL: Final = (
    "{what} runs what the checkout names (its scripts, compose files, packages or hooks), and runs write the "
    "checkouts, so this control-plane role does not start it; a run does it in its own pod"
)


class CheckoutContentRefusedError(RuntimeError):
    """A role of the control plane was asked to start what a checkout a run can write names."""


class QualityTool(StrEnum):
    """The checkout's quality tools a control-plane role hands to a run pod as a typed job and never starts."""

    VERIFY_GATES = "verify-gates"
    PUSH_GATE = "push-gate"
    REVIEW_EVIDENCE = "review-evidence"
    REVERT_SWEEP = "revert-sweep"
    MUTATION_RUN = "mutation-run"
    MUTANT_TABLE = "mutant-table"


def checkout_content_refusal(what: str) -> str:
    """Why *what* is not started here, or ``""`` where no run writes the checkouts."""
    return REFUSAL.format(what=what) if in_control_plane() else ""


def refuse_checkout_content(what: str) -> None:
    if reason := checkout_content_refusal(what):
        raise CheckoutContentRefusedError(reason)


def installed_roots() -> tuple[Path, ...]:
    """Where the running factory's own code is installed: its baked source tree, and its interpreter's packages."""
    source = teatree_source_root()
    baked = (source,) if PathHelpers.is_baked_generation_root(source) else ()
    packages = dict.fromkeys(Path(sysconfig.get_paths()[scheme]) for scheme in ("purelib", "platlib"))
    return (*baked, *packages)


def project_refusal(project: Path) -> str:
    """Why *project*'s own Python environment is not started here; ``""`` only for a project installed with the factory.

    The project is resolved with every link followed and must then lie in :func:`installed_roots`; a path that
    cannot be resolved, or lies anywhere else, is refused.
    """
    if not (refused := checkout_content_refusal(f"the Python environment of {project}")):
        return ""
    try:
        resolved = project.resolve(strict=True)
    except (OSError, RuntimeError):
        return refused
    roots = [root.resolve() for root in installed_roots()]
    return "" if any(resolved == root or resolved.is_relative_to(root) for root in roots) else refused
