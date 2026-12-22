"""Retire explicitly listed foreign-authored review-request rows without deleting history."""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, NoReturn, TypedDict, cast

import typer
from django.core.management.base import CommandError
from django.db import transaction
from django.utils import timezone
from django_typer.management import TyperCommand, command

from teatree.core.gates.review_request_authorship import owner_authorship as _owner_authorship
from teatree.core.models import ReviewRequestPost


class _ExportRow(TypedDict):
    id: int
    mr_url: str
    done_at: str | None


class _ExportPayload(TypedDict):
    cleanup_timestamp: str
    rows: list[_ExportRow]


@dataclass(frozen=True, slots=True)
class _Manifest:
    row_ids: tuple[int, ...]
    cleanup_timestamp: str = ""
    rows: tuple[_ExportRow, ...] = ()


def _abort(message: str) -> NoReturn:
    raise CommandError(message)


def _read_manifest(path: Path) -> _Manifest:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        _abort(f"could not read manifest {path}: {exc}")
    if not isinstance(payload, dict):
        _abort("manifest must be a JSON object")
    raw_rows = payload.get("rows", [])
    rows = (
        tuple(cast("_ExportRow", row) for row in raw_rows if isinstance(row, dict))
        if isinstance(raw_rows, list)
        else ()
    )
    raw_ids = payload.get("row_ids")
    if raw_ids is None and rows:
        raw_ids = [row.get("id") for row in rows]
    if not isinstance(raw_ids, list) or not raw_ids or any(not isinstance(row_id, int) for row_id in raw_ids):
        _abort("manifest row_ids must be a non-empty JSON list of integers")
    row_ids = tuple(raw_ids)
    if len(set(row_ids)) != len(row_ids):
        _abort("manifest row_ids must be unique")
    cleanup_timestamp = payload.get("cleanup_timestamp", "")
    if not isinstance(cleanup_timestamp, str):
        _abort("manifest cleanup_timestamp must be a string")
    return _Manifest(row_ids=row_ids, cleanup_timestamp=cleanup_timestamp, rows=rows)


def _rows_for_manifest(manifest: _Manifest, *, lock: bool = False) -> list[ReviewRequestPost]:
    query = ReviewRequestPost.objects.filter(pk__in=manifest.row_ids).order_by("pk")
    if lock:
        query = query.select_for_update()  # select-for-update: caller-atomic
    rows = list(query)
    if len(rows) != len(manifest.row_ids) or {row.pk for row in rows} != set(manifest.row_ids):
        _abort("manifest count mismatch: one or more ReviewRequestPost rows do not exist")
    return rows


def _prove_all_foreign(rows: list[ReviewRequestPost]) -> None:
    for row in rows:
        authorship = _owner_authorship(row.mr_url)
        if authorship is None:
            _abort(f"authorship unresolved for ReviewRequestPost {row.pk}; no rows changed")
        if authorship:
            _abort(f"manifest includes owner-authored ReviewRequestPost {row.pk}; no rows changed")


def _rollback_originals(manifest: _Manifest) -> dict[int, _ExportRow]:
    if not manifest.cleanup_timestamp or len(manifest.rows) != len(manifest.row_ids):
        _abort("rollback requires the unmodified export from a prior --apply")
    originals = {row["id"]: row for row in manifest.rows}
    if set(originals) != set(manifest.row_ids):
        _abort("rollback manifest row count/state mismatch")
    if any(row.get("done_at") is not None for row in manifest.rows):
        _abort("rollback manifest contains a non-null original done_at")
    return originals


def _already_rolled_back(
    rows: list[ReviewRequestPost],
    originals: dict[int, _ExportRow],
    cleanup_timestamp: str,
) -> bool:
    for row in rows:
        if row.mr_url != originals[row.pk]["mr_url"]:
            _abort("rollback manifest state mismatch; no rows changed")
    if all(row.done_at is None for row in rows):
        return True
    for row in rows:
        if row.done_at is None:
            _abort("rollback manifest state mismatch; no rows changed")
        if row.done_at.isoformat() != cleanup_timestamp:
            _abort("rollback timestamp mismatch; no rows changed")
    return False


def _validate_retirement_export(
    rows: list[ReviewRequestPost],
    manifest: _Manifest,
    export: _Manifest | None,
) -> str:
    if export is None or not export.cleanup_timestamp:
        _abort("manifest state mismatch: rows are already retired without a matching export")
    originals = {row["id"]: row for row in export.rows}
    if set(export.row_ids) != set(manifest.row_ids) or set(originals) != set(manifest.row_ids):
        _abort("manifest state mismatch: rollback export selects different rows")
    for row in rows:
        if originals[row.pk]["mr_url"] != row.mr_url or originals[row.pk]["done_at"] is not None:
            _abort("manifest state mismatch: rollback export does not match original rows")
    return export.cleanup_timestamp


def _export_payload(rows: list[ReviewRequestPost], cleanup_timestamp: str) -> _ExportPayload:
    return {
        "cleanup_timestamp": cleanup_timestamp,
        "rows": [
            {
                "id": row.pk,
                "mr_url": row.mr_url,
                "done_at": row.done_at.isoformat() if row.done_at is not None else None,
            }
            for row in rows
        ],
    }


def _write_export(path: Path, payload: _ExportPayload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


class Command(TyperCommand):
    @command()
    def handle(
        self,
        manifest: Annotated[Path, typer.Option("--manifest", help="JSON manifest containing exact row_ids.")],
        export: Annotated[
            Path | None,
            typer.Option("--export", help="Required rollback export path for --apply."),
        ] = None,
        *,
        apply: Annotated[bool, typer.Option("--apply", help="Apply the retirement; default is dry-run.")] = False,
        rollback: Annotated[
            bool,
            typer.Option("--rollback", help="Restore rows from a prior export manifest."),
        ] = False,
    ) -> None:
        """Retire only explicitly listed rows whose forge author is proved non-owner."""
        parsed = _read_manifest(manifest)
        if apply and rollback:
            _abort("--apply and --rollback are mutually exclusive")
        if rollback:
            self._rollback(parsed)
            return
        rows = _rows_for_manifest(parsed)
        _prove_all_foreign(rows)
        if not apply:
            if any(row.done_at is not None for row in rows):
                _abort("manifest state mismatch: dry-run includes an already retired row")
            self.stdout.write(json.dumps({"action": "dry_run", "row_ids": list(parsed.row_ids)}))
            return
        if export is None:
            _abort("--export is required with --apply")
        self._apply(parsed, export)

    def _apply(self, manifest: _Manifest, export: Path) -> None:
        with transaction.atomic():
            rows = _rows_for_manifest(manifest, lock=True)
            _prove_all_foreign(rows)
            if all(row.done_at is not None for row in rows):
                existing = _read_manifest(export) if export.exists() else None
                cleanup_timestamp = _validate_retirement_export(rows, manifest, existing)
                if any(row.done_at.isoformat() != cleanup_timestamp for row in rows if row.done_at is not None):
                    _abort("manifest state mismatch: rows were retired by a different operation")
                self.stdout.write(json.dumps({"action": "already_retired", "row_ids": list(manifest.row_ids)}))
                return
            if any(row.done_at is not None for row in rows):
                _abort("manifest state mismatch: selected rows mix open and retired state")
            stamp = timezone.now()
            _write_export(export, _export_payload(rows, stamp.isoformat()))
            updated = ReviewRequestPost.objects.filter(
                pk__in=manifest.row_ids,
                done_at__isnull=True,
            ).update(done_at=stamp)
            if updated != len(rows):
                _abort("manifest state changed during cleanup; transaction rolled back")
        self.stdout.write(json.dumps({"action": "retired", "count": len(rows), "done_at": stamp.isoformat()}))

    def _rollback(self, manifest: _Manifest) -> None:
        originals = _rollback_originals(manifest)
        with transaction.atomic():
            rows = _rows_for_manifest(manifest, lock=True)
            if _already_rolled_back(rows, originals, manifest.cleanup_timestamp):
                self.stdout.write(json.dumps({"action": "already_rolled_back", "row_ids": list(manifest.row_ids)}))
                return
            updated = ReviewRequestPost.objects.filter(
                pk__in=manifest.row_ids,
                done_at=manifest.cleanup_timestamp,
            ).update(done_at=None)
            if updated != len(rows):
                _abort("rollback state changed concurrently; transaction rolled back")
        self.stdout.write(json.dumps({"action": "rolled_back", "count": len(rows)}))
