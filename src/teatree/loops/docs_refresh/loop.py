from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from teatree.config import clone_root
from teatree.core.connector_keys import Connector
from teatree.loops.base import LoopDeterminism, MiniLoop
from teatree.path_helpers import PathHelpers
from teatree.skill_support.demands import DOCS_REFRESH_SKILL

DOCS_REFRESH_MAX_PAGES = 5

if TYPE_CHECKING:
    from teatree.core.backend_factory import OverlayBackends
    from teatree.loop.job_identity import _ScannerJob
    from teatree.loop.scanners.base import ScanSignal
    from teatree.loop.scanners.docs_refresh import DocsRefreshScanner


@dataclass(slots=True)
class CadenceScanner:
    scanner: "DocsRefreshScanner"
    name: str = "docs_refresh"

    def scan(self) -> "list[ScanSignal]":
        from teatree.loop.scanners.base import ScanSignal

        return self.scanner.scan() or [
            ScanSignal(
                kind="docs_refresh.not_due",
                summary="no documentation refresh task is required",
                payload={"reason": "no stale documentation or a refresh task already owns it"},
            )
        ]


def history_checkout(root: Path) -> Path:
    """*root*, or for a baked image tree (no history) the clone its stamped generation commit lives in."""
    from teatree.core.worktree.clone_scan import clone_holding_commit

    generation = PathHelpers.baked_generation(root)
    return (clone_holding_commit(clone_root(), generation) or root) if generation else root


def _build_jobs(*, backends: "list[OverlayBackends] | None" = None, **_: object) -> "list[_ScannerJob]":
    from teatree.core.overlays.repo_ownership import core_owner_overlay
    from teatree.loop.global_scanner_factories import _resolve_t3_repo
    from teatree.loop.job_identity import _ScannerJob
    from teatree.loop.scanners.docs_refresh import DocsRefreshScanner

    owner = core_owner_overlay()
    if owner is None:
        return []
    root = _resolve_t3_repo()
    if root is None:
        root = Path(__file__).resolve().parents[4]
    root = history_checkout(root)
    backend = next((item for item in backends or [] if item.name == owner), None)
    scanner = DocsRefreshScanner(
        root=root,
        overlay_name=owner,
        host=backend.host if backend is not None else None,
        skill=DOCS_REFRESH_SKILL,
        max_pages=DOCS_REFRESH_MAX_PAGES,
    )
    return [_ScannerJob(scanner=CadenceScanner(scanner), overlay="")]


MINI_LOOP = MiniLoop(
    name="docs_refresh",
    default_cadence_seconds=604800,
    build_jobs=_build_jobs,
    declared_reach=frozenset(),
    determinism=LoopDeterminism.AI,
    connectors=frozenset({Connector.FORGE}),
)
