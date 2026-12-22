"""Repo-freshness snapshot for the statusline header and ``tick-meta.json``.

The ``run_tick`` orchestrator delegates here for everything that
captures "how stale is each repo we track?" — the answer is written
to the sidecar ``tick-meta.json`` so the statusline rendering hook
(and ``t3 loop status``) can show staleness without re-shelling
``git`` at display time.
"""

import datetime as dt
import logging
from collections.abc import Mapping
from pathlib import Path

from teatree.loop.admit_budget import load_meta, meta_path, update_meta
from teatree.paths import SourceTree

logger = logging.getLogger(__name__)

FRESHNESS_TTL_SECONDS = 300

type RepoFreshness = dict[str, int | str]


def _fetch_epoch(git_dir: Path) -> int:
    fetch_head = git_dir / "FETCH_HEAD"
    return int(fetch_head.stat().st_mtime) if fetch_head.is_file() else 0


def _repo_freshness(repo_path: Path) -> RepoFreshness | None:
    """Snapshot a repo's freshness for the statusline header.

    The ``path`` field is included so the statusline hook can recompute
    ``behind`` inline after a ``git pull`` — otherwise the cached value
    stays stale until the next tick (~12 min later).
    """
    from teatree.utils.run import run_allowed_to_fail

    git_dir = repo_path / ".git"
    if not git_dir.exists():
        return None
    result = run_allowed_to_fail(
        ["git", "rev-list", "HEAD..origin/main", "--count"],
        cwd=repo_path,
        expected_codes=None,
        timeout=5,
    )
    try:
        behind = int(result.stdout.strip()) if result.returncode == 0 else -1
    except ValueError:
        behind = -1
    return {"behind": behind, "fetch_epoch": _fetch_epoch(git_dir), "path": str(repo_path)}


def _repos_from_toml() -> dict[str, Path]:
    """Extract repo paths from the DB overlays registry."""
    from teatree.config import clone_root, load_config

    overlays_cfg = load_config().raw.get("overlays") or {}
    # ``workspace_repos`` resolve to CLONES, so join them under the CLONE root.
    # The legacy ``[teatree] workspace_dir`` key is retired (DB-home now); reading
    # it here would honour a value ignored everywhere else, so route through the
    # one clone-root accessor (env ``T3_WORKSPACE_DIR`` → default ``~/workspace``).
    workspace_dir = clone_root()
    repos: dict[str, Path] = {}
    for name, overlay in overlays_cfg.items():
        if not isinstance(overlay, dict):
            continue
        if "path" in overlay:
            repos[name] = Path(str(overlay["path"])).expanduser()
        for repo_slug in overlay.get("workspace_repos", []):
            if isinstance(repo_slug, str):
                repos[repo_slug.split("/")[-1]] = workspace_dir / repo_slug
    return repos


def _still_fresh(cached: Mapping[str, object], repo_path: Path, now: int) -> bool:
    """A snapshot is stale once a fetch completes in or after the second it was taken, or when the TTL lapses."""
    checked = cached.get("checked_epoch")
    git_dir = repo_path / ".git"
    return (
        cached.get("path") == str(repo_path)
        and isinstance(checked, int)
        and now - checked < FRESHNESS_TTL_SECONDS
        and git_dir.exists()
        and _fetch_epoch(git_dir) < checked
    )


def _collect_repo_freshness(previous: object = None, *, now: int = 0) -> dict[str, RepoFreshness]:
    repos: dict[str, Path] = {}
    if (tree := SourceTree.configured()) is not None:
        repos["t3"] = tree
    repos.update(_repos_from_toml())
    recorded = previous if isinstance(previous, Mapping) else {}
    snapshot: dict[str, RepoFreshness] = {}
    for label, path in repos.items():
        cached = recorded.get(label)
        if isinstance(cached, dict) and _still_fresh(cached, path, now):
            snapshot[label] = cached
        elif (info := _repo_freshness(path)) is not None:
            snapshot[label] = {**info, "checked_epoch": now}
    return snapshot


def _registered_overlays() -> list[object]:
    """Every registered overlay instance, or ``[]`` on any discovery failure.

    Fail-open so a broken overlay registry never blanks the statusline.
    """
    try:
        from teatree.core.overlay_loader import get_all_overlays

        return list(get_all_overlays().values())
    except Exception:
        logger.warning("overlay discovery failed for statusline segments — no overlay segments", exc_info=True)
        return []


def _statusline_segments() -> list[dict[str, str]]:
    """Assemble the contributed inline statusline segments (core + overlays).

    Core contributes the cost chip as the first ``usage``-placed segment; each
    registered overlay then contributes zero or more via
    ``get_statusline_segments``. Every producer fails open to no segment (the
    ``_cost_chip`` contract, extended per overlay), so a broken producer can
    never blank the line. Returns the segments as plain dicts for
    ``tick-meta.json``.
    """
    from teatree.core.statusline_segment import StatuslineSegment

    segments: list[StatuslineSegment] = []
    chip = _cost_chip()
    if chip:
        # The cost chip keeps its neutral (blue) render: color ``None`` falls to
        # the shell's default palette arm, so the migration is byte-for-byte.
        segments.append(StatuslineSegment(id="cost_chip", text=chip, placement="usage"))
    for overlay in _registered_overlays():
        try:
            contributed = overlay.get_statusline_segments()  # ty: ignore[unresolved-attribute]
        except Exception:
            logger.warning("overlay statusline segments producer failed — skipping", exc_info=True)
            continue
        segments.extend(seg for seg in contributed if isinstance(seg, StatuslineSegment))
    return [seg.as_meta() for seg in segments]


def _cost_chip() -> str:
    """The SDK-equivalent cost chip for the sidecar, or ``""`` when silent.

    The statusline header (``hooks/scripts/statusline.sh``) reads this from
    ``tick-meta.json`` and renders it in the usage group right after the
    weekly (``7d=``) rate-limit segment. Computing it here (Python) and
    handing the rendered string to the shell keeps the dollar figure in one
    place. Fails open to ``""`` so a broken cost read never blanks the line.
    """
    from teatree.loop.rendering import cost_chip_lines

    lines = cost_chip_lines()
    return lines[0] if lines else ""


def _write_tick_meta(started_at: dt.datetime, *, target: Path | None = None) -> None:
    from teatree.config import LOOP_CADENCE_SECONDS
    from teatree.loop.statusline import default_path

    path = meta_path(target or default_path())
    epoch = int(started_at.timestamp())
    cached = load_meta(path).get("freshness")
    update_meta(
        path,
        {
            "next_epoch": epoch + LOOP_CADENCE_SECONDS,
            "cadence": LOOP_CADENCE_SECONDS,
            "rendered_at": epoch,
            "freshness": _collect_repo_freshness(cached, now=epoch),
            "segments": _statusline_segments(),
        },
        timestamp_key="rendered_at",
    )
