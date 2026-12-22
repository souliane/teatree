"""Read an evidence reference back, and flag the asks whose artefact is no longer what was recorded."""

import hashlib
import logging
import os
import stat
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from teatree.forge_client.gitlab_mr_state import read_merge_request
from teatree.forge_credentials import ForgeTokenState, resolve_url_token
from teatree.ops.models.owner_ask import OwnerAsk, OwnerAskEvent
from teatree.ops.models.owner_ask_values import Evidence
from teatree.ops.models.owner_ask_vocabulary import READ_BACK_KINDS, Actor, AskOrigin, AskState, EventKind, RefKind
from teatree.types import ScannerError
from teatree.url_classify import repo_and_iid

logger = logging.getLogger(__name__)

SHA_PREFIX_CHARACTERS = 12
#: A read-back digests its artefact whole, so it reads none larger than this.
READ_BACK_MAX_BYTES = 16 * 1024 * 1024


class ReadBackError(Exception):
    pass


def _digest(content: bytes) -> str:
    return f"sha256:{hashlib.sha256(content).hexdigest()}"


def _regular_bytes(path: str) -> bytes:
    """The bytes of a regular file: a pipe or a device could block the reader, and a link could be swapped in."""
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                msg = f"cannot read {path}: not a regular file"
                raise ReadBackError(msg)
            content = handle.read(READ_BACK_MAX_BYTES + 1)
    except OSError as exc:
        msg = f"cannot read {path}: {exc}"
        raise ReadBackError(msg) from exc
    except ValueError as exc:
        msg = f"cannot read {path!r}: {exc}"
        raise ReadBackError(msg) from exc
    if len(content) > READ_BACK_MAX_BYTES:
        msg = f"cannot read {path}: larger than {READ_BACK_MAX_BYTES} bytes"
        raise ReadBackError(msg)
    return content


def _read_file(ref: str) -> str:
    return _digest(_regular_bytes(ref))


def _read_snippet(ref: str) -> str:
    path, _, line_number = ref.rpartition(":")
    if not line_number.isdecimal() or int(line_number) < 1:
        msg = f"cannot read {ref}: a snippet reference is path:line, counting lines from 1"
        raise ReadBackError(msg)
    content = _regular_bytes(path)
    try:
        return _digest(content.decode("utf-8").splitlines()[int(line_number) - 1].strip().encode())
    except (ValueError, IndexError) as exc:
        msg = f"cannot read line {line_number} of {path}: {exc}"
        raise ReadBackError(msg) from exc


def _read_forge_mr(ref: str) -> str:
    parsed = repo_and_iid(ref)
    resolution = resolve_url_token(ref, credential="gitlab_token")
    if parsed is None or resolution.state is not ForgeTokenState.TOKEN:
        msg = f"cannot read {ref}: not a merge request URL, or no read token for it"
        raise ReadBackError(msg)
    project, iid = parsed
    try:
        merge_request = read_merge_request(ref, project=project, iid=str(iid), token=resolution.token)
    except ScannerError as exc:
        msg = f"cannot read {ref}: {exc}"
        raise ReadBackError(msg) from exc
    state, head = merge_request.get("state"), merge_request.get("sha")
    if not (isinstance(state, str) and state and isinstance(head, str) and head):
        msg = f"cannot read {ref}: the answer carries no merge request state and head"
        raise ReadBackError(msg)
    return f"{state}@{head[:SHA_PREFIX_CHARACTERS]}"


_READERS = {RefKind.FILE: _read_file, RefKind.SNIPPET: _read_snippet, RefKind.FORGE_MR: _read_forge_mr}


def absolute(ref_kind: str, ref: str) -> str:
    """A file or snippet reference as the absolute path a later `verify` re-reads from any directory."""
    if ref_kind == RefKind.FILE:
        return str(Path(ref).resolve())
    if ref_kind == RefKind.SNIPPET:
        path, _, line_number = ref.rpartition(":")
        return f"{Path(path).resolve()}:{line_number}"
    return ref


def read_back(ref_kind: str, ref: str) -> str:
    return _READERS[RefKind(ref_kind)](ref)


@dataclass(frozen=True, slots=True)
class ReadBack:
    kind: str
    ref: str
    observed: str = ""
    failure: str = ""

    @property
    def evidence(self) -> Evidence:
        return Evidence(self.kind, self.ref, self.observed)


def read_each(references: Iterable[Mapping[str, object]], *, workspace: Path | None = None) -> list[ReadBack]:
    """Each ``{kind, ref}`` reference of a read-back kind read back now, in order; one not read says why.

    With *workspace*, a file or snippet outside it is not read: the loop reads a run's references on its word.
    """
    readings: list[ReadBack] = []
    for reference in references:
        kind = str(reference.get("kind", ""))
        if kind not in READ_BACK_KINDS:
            continue
        ref = str(reference.get("ref", ""))
        try:
            ref = absolute(kind, ref)
            _require_inside(kind, ref, workspace)
            readings.append(ReadBack(kind, ref, observed=read_back(kind, ref)))
        except ReadBackError as exc:
            readings.append(ReadBack(kind, ref, failure=str(exc)))
        except ValueError as exc:
            readings.append(ReadBack(kind, ref, failure=f"cannot read {ref!r}: {exc}"))
    return readings


def _require_inside(kind: str, ref: str, workspace: Path | None) -> None:
    if workspace is None or kind not in {RefKind.FILE, RefKind.SNIPPET}:
        return
    path = ref.rpartition(":")[0] if kind == RefKind.SNIPPET else ref
    if not Path(path).resolve().is_relative_to(workspace.resolve()):
        msg = f"cannot read {path}: it is outside the workspace {workspace}"
        raise ReadBackError(msg)


def _recorded(ask: OwnerAsk) -> dict[tuple[str, str], str]:
    events = ask.events.filter(ref_kind__in=READ_BACK_KINDS, kind__in=(EventKind.TRANSITION, EventKind.EVIDENCE))
    return {(event.ref_kind, event.ref): event.observed for event in events.order_by("pk")}


def verify(asks: "list[OwnerAsk]") -> tuple[list[OwnerAskEvent], list[str]]:
    """The changed references (new and still uncleared), and one line per reference that could not be read at all."""
    changed: list[OwnerAskEvent] = []
    unreadable: list[str] = []
    for ask in asks:
        outstanding = {
            (event.ref_kind, event.ref): event
            for event in OwnerAskEvent.objects.outstanding_mismatches().filter(ask=ask)
        }
        for (ref_kind, ref), recorded in _recorded(ask).items():
            try:
                current = read_back(ref_kind, ref)
            except ReadBackError as exc:
                unreadable.append(f"ask:{ask.pk} {exc}")
                continue
            flagged = outstanding.get((ref_kind, ref))
            if current == recorded:
                if flagged is not None:
                    ask.log(EventKind.VERIFY_CLEARED, Actor.LOOP, Evidence(ref_kind, ref, current))
                continue
            observed = f"was {recorded}; now {current}"
            if flagged is None or flagged.observed != observed:
                flagged = ask.log(EventKind.VERIFY_MISMATCH, Actor.LOOP, Evidence(ref_kind, ref, observed))
            changed.append(flagged)
    return changed, unreadable


def close_delivered_obligations() -> tuple[list[int], list[str]]:
    """Close each delivered obligation the owner did not raise once every artefact it recorded reads back unchanged.

    Returns the closed ask ids and one line per reference that could not be read, which keeps its ask delivered.
    """
    closed: list[int] = []
    unreadable: list[str] = []
    for ask in OwnerAsk.objects.filter(state=AskState.DELIVERED).exclude(origin=AskOrigin.OWNER):
        changed, not_read = verify([ask])
        for line in not_read:
            logger.warning("delivered obligation left open: %s", line)
        unreadable.extend(not_read)
        if changed or not_read:
            continue
        delivered = ask.events.filter(kind=EventKind.TRANSITION, to_state=AskState.DELIVERED).last()
        ask.close_as_delivered(Evidence(delivered.ref_kind, delivered.ref, delivered.observed))
        closed.append(ask.pk)
    return closed, unreadable
