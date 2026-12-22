import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict, cast

from teatree.quality.kill_matrix import KillRow
from teatree.utils.git_run import run_strict

STORE_DIR = "t3"
TABLE_FILE = "mutant-table.json"
JUSTIFICATIONS_FILE = "mutant-justifications.json"


class ReceiptError(RuntimeError):
    pass


class _RowPayload(TypedDict):
    node: str
    killed: list[str]
    survived: list[str]
    inconclusive: list[str]
    hash: str


class _TablePayload(TypedDict):
    head: str
    base: str
    engine: str
    rows: list[_RowPayload]
    blobs: dict[str, str]


class _JustificationPayload(TypedDict):
    hash: str
    why: str


def store_path(repo: Path, name: str) -> Path:
    raw = Path(run_strict(repo=str(repo), args=["rev-parse", "--git-path", f"{STORE_DIR}/{name}"]))
    return raw if raw.is_absolute() else repo / raw


def _write_atomically(path: Path, payload: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    scratch = path.with_suffix(f".{os.getpid()}.tmp")
    scratch.write_text(json.dumps(payload, indent=1, sort_keys=True), encoding="utf-8")
    scratch.replace(path)
    if json.loads(path.read_text(encoding="utf-8")) != json.loads(json.dumps(payload)):
        msg = f"{path} does not read back as written"
        raise ReceiptError(msg)


def _read_json(path: Path) -> object | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as unreadable:
        msg = f"{path} is not valid JSON: {unreadable}"
        raise ReceiptError(msg) from unreadable


@dataclass(frozen=True, slots=True)
class MutantTable:
    head: str
    base: str
    engine: str
    rows: tuple[KillRow, ...]
    hashes: Mapping[str, str]
    blobs: Mapping[str, str]

    def write(self, repo: Path) -> None:
        payload: _TablePayload = {
            "head": self.head,
            "base": self.base,
            "engine": self.engine,
            "rows": [
                {
                    "node": row.node,
                    "killed": list(row.killed),
                    "survived": list(row.survived),
                    "inconclusive": list(row.inconclusive),
                    "hash": self.hashes[row.node],
                }
                for row in self.rows
            ],
            "blobs": dict(self.blobs),
        }
        _write_atomically(store_path(repo, TABLE_FILE), payload)

    @classmethod
    def read(cls, repo: Path) -> "MutantTable | None":
        raw = _read_json(store_path(repo, TABLE_FILE))
        if raw is None:
            return None
        try:
            payload = cast("_TablePayload", raw)
            rows = tuple(
                KillRow(r["node"], tuple(r["killed"]), tuple(r["survived"]), tuple(r["inconclusive"]), ())
                for r in payload["rows"]
            )
            return cls(
                payload["head"],
                payload["base"],
                payload["engine"],
                rows,
                {r["node"]: r["hash"] for r in payload["rows"]},
                payload["blobs"],
            )
        except (KeyError, TypeError) as malformed:
            msg = f"{store_path(repo, TABLE_FILE)} is not a mutant table: {malformed!r}"
            raise ReceiptError(msg) from malformed


@dataclass(frozen=True, slots=True)
class Justifications:
    entries: Mapping[str, _JustificationPayload]

    @classmethod
    def read(cls, repo: Path) -> "Justifications":
        raw = _read_json(store_path(repo, JUSTIFICATIONS_FILE))
        return cls({} if raw is None else cast("Mapping[str, _JustificationPayload]", raw))

    def with_entry(self, node: str, fingerprint: str, why: str) -> "Justifications":
        return Justifications({**self.entries, node: {"hash": fingerprint, "why": why}})

    def write(self, repo: Path) -> None:
        _write_atomically(store_path(repo, JUSTIFICATIONS_FILE), self.entries)

    def valid_for(self, hashes: Mapping[str, str]) -> set[str]:
        return {node for node, entry in self.entries.items() if hashes.get(node) == entry["hash"]}
