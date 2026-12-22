"""A ticket's folder under its overlay's worktree root, and when it goes: once no checkout is left in it."""

import os
import shutil
import stat
from contextlib import suppress
from pathlib import Path

from django.db.models import Q

from teatree.config import worktree_root
from teatree.core.evidence.capture_receipts import POSTED_CAPTURES, CaptureVersion
from teatree.core.models import Ticket, Worktree
from teatree.core.models.e2e_mandatory_run import is_note_link
from teatree.core.worktree.worktree_env import CACHE_DIRNAME, E2E_CAPTURE_CACHE


def empty_subfolders(ticket_dir: Path) -> list[Path]:
    return [child for child in ticket_dir.iterdir() if child.is_dir() and not any(child.iterdir())]


def remove_if_empty(ticket_dir: Path) -> bool:
    """Remove the folder once it holds nothing but the empty folders reaped worktrees leave; whether it went."""
    for child in empty_subfolders(ticket_dir):
        with suppress(OSError):
            child.rmdir()
    if any(ticket_dir.iterdir()):
        return False
    try:
        ticket_dir.rmdir()
    except OSError:
        return False
    return True


def remove_finished(checkout: Path, *, overlay: str | None, ticket_id: int | None = None) -> bool:
    """Remove a finished ticket directory only when its local evidence can be released."""
    ticket_dir = checkout.parent
    try:
        if not _real_folder(ticket_dir) or ticket_dir.resolve().parent != worktree_root(overlay=overlay).resolve():
            return False
        cache = ticket_dir / CACHE_DIRNAME
        others = [child for child in ticket_dir.iterdir() if child.name != CACHE_DIRNAME]
        if any(not _real_folder(child) or any(child.iterdir()) for child in others) or _registered_under(ticket_dir):
            return False
        if os.path.lexists(cache) and not _release_cache(cache, ticket_id):
            return False
        return remove_if_empty(ticket_dir)
    except OSError:
        return False


def _release_cache(cache: Path, ticket_id: int | None) -> bool:
    if not _real_folder(cache):
        return False
    captures = cache.parent / E2E_CAPTURE_CACHE
    if os.path.lexists(captures) and not _release_captures(captures, _posted_versions(ticket_id)):
        return False
    for child in cache.iterdir():
        if child == captures:
            return False
        if _real_folder(child):
            shutil.rmtree(child)
        else:
            child.unlink()
    cache.rmdir()
    return True


def _posted_versions(ticket_id: int | None) -> set[str]:
    if ticket_id is None:
        return set()
    extra = Ticket.objects.filter(pk=ticket_id).values_list("extra", flat=True).first()
    receipts = extra.get(POSTED_CAPTURES) if isinstance(extra, dict) else None
    if not isinstance(receipts, dict):
        return set()
    return {
        key
        for link, keys in receipts.items()
        if isinstance(link, str) and is_note_link(link) and isinstance(keys, list)
        for key in keys
        if isinstance(key, str)
    }


def _release_captures(path: Path, posted: set[str]) -> bool:
    if not _real_folder(path):
        version = CaptureVersion.read(path) if posted else None
        return version is not None and version.key in posted and version.release()
    for child in list(path.iterdir()):
        _release_captures(child, posted)
    if any(path.iterdir()):
        return False
    path.rmdir()
    return True


def _real_folder(path: Path) -> bool:
    return stat.S_ISDIR(path.lstat().st_mode)


def _registered_under(ticket_dir: Path) -> bool:
    spellings = {f"{ticket_dir}{os.sep}", f"{ticket_dir.resolve()}{os.sep}"}
    under = Q()
    for spelling in spellings:
        under |= Q(extra__worktree_path__startswith=spelling)
    return Worktree.objects.filter(under).exists()


__all__ = ["empty_subfolders", "remove_finished", "remove_if_empty"]
