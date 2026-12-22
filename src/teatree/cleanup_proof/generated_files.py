"""Generator receipts that prove an ignored file can be recreated byte-for-byte."""

import logging
from hashlib import sha256
from pathlib import Path
from pkgutil import resolve_name
from typing import TYPE_CHECKING, cast

from django.core.exceptions import ImproperlyConfigured
from django.db import DatabaseError
from django.db.models import Q, QuerySet

if TYPE_CHECKING:
    from teatree.core.models import Worktree
    from teatree.core.models.types import WorktreeExtra

_RECEIPT_PREFIX = "factory_generated_file_"
logger = logging.getLogger(__name__)


def write_text_if_absent(checkout: Path, target: Path, content: str) -> None:
    if target.is_file():
        if target.read_text(encoding="utf-8") == content:
            record_generated_file(checkout, target)
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    record_generated_file(checkout, target)


def record_generated_file(checkout: Path, target: Path) -> None:
    try:
        relative = target.relative_to(checkout).as_posix()
        digest = _digest(target)
    except (OSError, ValueError):
        return
    key = f"{_RECEIPT_PREFIX}{sha256(relative.encode()).hexdigest()}"
    receipt = {"path": relative, "sha256": digest}
    rows = _registered_rows(checkout)
    if rows is None:
        return
    for row in rows:
        try:
            row.merge_extra(set_keys=cast("WorktreeExtra", {key: receipt}))
        except (DatabaseError, ImproperlyConfigured, RuntimeError) as exc:
            logger.warning("Generated-file receipt was not stored for %s: %s", target, exc)


def file_matches_record(checkout: Path, target: Path) -> bool:
    try:
        relative = target.relative_to(checkout).as_posix()
        digest = _digest(target)
    except (OSError, ValueError):
        return False
    rows = _registered_rows(checkout)
    if rows is None:
        return False
    for row in rows:
        for key, value in (row.extra or {}).items():
            if key.startswith(_RECEIPT_PREFIX) and value == {"path": relative, "sha256": digest}:
                return True
    return False


def _registered_rows(checkout: Path) -> "tuple[Worktree, ...] | None":
    try:
        return tuple(_rows_for(checkout))
    except (DatabaseError, ImproperlyConfigured, RuntimeError) as exc:
        logger.warning("Generated-file receipts are unavailable for %s: %s", checkout, exc)
        return None


def _rows_for(checkout: Path) -> "QuerySet[Worktree]":
    worktree = cast("type[Worktree]", resolve_name("teatree.core.models.Worktree"))
    literal = str(checkout)
    resolved = str(checkout.resolve())
    return worktree.objects.filter(Q(extra__worktree_path=literal) | Q(extra__worktree_path=resolved)).distinct()


def _digest(path: Path) -> str:
    return sha256(path.read_bytes()).hexdigest()
