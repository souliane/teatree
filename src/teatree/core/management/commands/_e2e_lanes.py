"""The ``e2e lanes`` verb: derive ``{lane: [spec, ...]}`` from overlay seams.

``run_provenance(spec_path)`` maps a spec to its lane; this is the inverse, the split a
CI matrix needs. It enumerates the overlay's specs (:meth:`E2eHooks.spec_paths`) and
groups them by :meth:`E2eHooks.run_provenance`, so the matrix derives from the manifest
the overlay already registered rather than a hand-maintained spec glob.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import IO

from teatree.core.machine_output import emit
from teatree.core.modelkit.e2e_lane import UNASSIGNED_LANE, E2eLane
from teatree.core.modelkit.gate_verdict import EvidenceUnavailableError
from teatree.core.overlay import OverlayBase

__all__ = ["UNASSIGNED_LANE", "LaneOptions", "lane_split", "resolve_execution_lane", "run_lanes"]


@dataclass(frozen=True, slots=True)
class LaneOptions:
    """The ``e2e lanes`` output-shape flags, bundled to keep the seam call narrow."""

    as_json: bool = False
    names: bool = False
    lane: str = ""


def resolve_execution_lane(
    overlay: OverlayBase, spec: str, *, write_error: Callable[[str], None]
) -> tuple[str, E2eLane]:
    try:
        return overlay.execution_lane(spec)
    except EvidenceUnavailableError as exc:
        write_error(str(exc))
        raise SystemExit(2) from exc


def lane_split(overlay: OverlayBase) -> dict[str, list[str]]:
    """Group the overlay's registered specs by their ``run_provenance`` lane.

    Returns ``{lane: [spec, ...]}`` with both lanes and specs sorted, so the
    emitted matrix is deterministic across runs.
    """
    grouped: dict[str, list[str]] = {}
    for spec in overlay.spec_paths():
        lane = overlay.lane_id(spec)
        grouped.setdefault(lane, []).append(spec)
    return {lane: sorted(specs) for lane, specs in sorted(grouped.items())}


def run_lanes(options: LaneOptions, *, overlay: OverlayBase, out: IO[str], err: IO[str]) -> dict[str, list[str]]:
    """Emit the lane split for ``e2e lanes``; return it for programmatic callers.

    ``options.lane`` filters to a single lane (empty keeps all). ``as_json`` prints the
    ``{lane: [spec, ...]}`` object (a CI matrix); ``names`` prints every spec one
    per line (a shell loop); the default prints one ``lane: spec, ...`` line per
    lane on stderr.

    ``--names`` stays on stdout: it is a SECOND machine format (a shell loop
    reads it), not the human view the seam routes to stderr.
    """
    split = lane_split(overlay)
    if options.lane:
        split = {options.lane: split.get(options.lane, [])}
    if options.names:
        out.write("\n".join(spec for specs in split.values() for spec in specs))
        return split
    emit(
        split,
        json_output=options.as_json,
        out=out,
        err=err,
        human="\n".join(f"{lane_name}: {', '.join(specs)}" for lane_name, specs in split.items()),
    )
    return split
