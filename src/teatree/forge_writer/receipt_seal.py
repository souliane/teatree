"""The receipt the worker signs and the writer only checks: one merge request's verdict and clearance at one head."""

import base64
import binascii
import datetime as dt
import json
import os
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Self, TypedDict

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from teatree.forge_writer.owner_request import (
    ColleagueFacts,
    MalformedOwnerRequestError,
    OwnerRequest,
    Receipts,
    SignedReceipt,
)
from teatree.utils.gitlab_project_path import canonical_project_path

# Never a prefix of the slot challenge domain the same worker key signs, so neither signature passes as the other.
DOMAIN = b"factory-forge-writer-receipt/1\0"
VERSION = 1
# A writer that predates the author facts reads only VERSION, so it refuses a factory receipt it cannot judge.
FACTORY_VERSION = 2
READABLE_VERSIONS = frozenset({VERSION, FACTORY_VERSION})
PUBLIC_KEY_SETTING = "FACTORY_FORGE_WRITER_RECEIPT_PUBLIC_KEY"
DEFAULT_PUBLIC_KEY = "/run/factory-agent-trust/worker.pub"


class ReceiptBody(TypedDict, total=False):
    """A receipt payload as parsed from JSON: every value is checked before the writer trusts it."""

    version: object
    project: object
    iid: object
    head: object
    expires_at: object
    verb: object
    text: object
    review: object
    clear: object
    colleague: object
    admin_approval: object


class ColleagueBody(TypedDict):
    factory_logins: list[str]
    delivering_ticket: int | None
    consent: str
    renovate: bool
    owner_order: str
    counted_approvers: list[str]
    ordered_by: list[str]


class ReceiptRefusedError(ValueError):
    pass


class ReceiptSealError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class Claim:
    """What a receipt is about: the merge request, the head, the act and the moment it stops counting."""

    project: str
    iid: int
    head: str
    expires_at: int
    verb: str
    text: str
    forge: str = "gitlab"


def signing_key(path: Path) -> Ed25519PrivateKey:
    try:
        return Ed25519PrivateKey.from_private_bytes(path.read_bytes())
    except (OSError, ValueError) as exc:
        msg = f"the worker's receipt key at {path} cannot be read ({type(exc).__name__}), so no receipt was signed"
        raise ReceiptSealError(msg) from exc


def seal(receipts: Receipts, claim: Claim, key: Ed25519PrivateKey, *, version: int = VERSION) -> SignedReceipt:
    body = {
        "version": version,
        **asdict(claim),
        "review": asdict(receipts.review) if receipts.review else None,
        "clear": asdict(receipts.clear) if receipts.clear else None,
        "colleague": _colleague_body(receipts.colleague),
        "admin_approval": receipts.admin_approval,
    }
    payload = json.dumps(body, sort_keys=True, separators=(",", ":"))
    signature = key.sign(DOMAIN + payload.encode())
    return SignedReceipt(payload, base64.b64encode(signature).decode("ascii"))


def _colleague_body(facts: ColleagueFacts | None) -> ColleagueBody | None:
    if facts is None:
        return None
    return {
        "factory_logins": list(facts.factory_logins),
        "delivering_ticket": facts.delivering_ticket,
        "consent": facts.consent,
        "renovate": facts.renovate,
        "owner_order": facts.owner_order,
        "counted_approvers": list(facts.counted_approvers),
        "ordered_by": list(facts.ordered_by),
    }


def public_key_path() -> Path:
    return Path(os.environ.get(PUBLIC_KEY_SETTING) or DEFAULT_PUBLIC_KEY)


@dataclass(frozen=True, slots=True)
class ReceiptCheck:
    """The writer's check of a receipt against the merge request and the head it is asked to act on."""

    public_key: Path
    now: float

    @classmethod
    def at_current_time(cls) -> Self:
        return cls(public_key_path(), time.time())

    def opened(self, request: OwnerRequest) -> Receipts:
        receipt, iid, head = request.receipt, request.iid, request.head
        project = canonical_project_path(request.project) or request.project
        if receipt is None:
            msg = "the request carries no receipt signed by the worker"
            raise ReceiptRefusedError(msg)
        self._verify(receipt)
        body = _body(receipt.payload)
        if body.get("verb") != request.verb.value:
            msg = f"the receipt is for {body.get('verb') or 'no act'}, not {request.verb.value}"
            raise ReceiptRefusedError(msg)
        if body.get("text") != request.sealed_text:
            msg = f"the receipt is for another text than the {request.verb.value} asked"
            raise ReceiptRefusedError(msg)
        if body.get("forge", "gitlab") != request.forge:
            msg = f"the receipt is for {body.get('forge', 'gitlab')}, not {request.forge}"
            raise ReceiptRefusedError(msg)
        if (body.get("project"), body.get("iid")) != (project, iid):
            msg = f"the receipt is for {body.get('project')}!{body.get('iid')}, not {project}!{iid}"
            raise ReceiptRefusedError(msg)
        signed_head = str(body.get("head") or "")
        if signed_head != head:
            msg = f"the receipt is for the head {signed_head[:8] or 'none'}, not the head {head[:8]}"
            raise ReceiptRefusedError(msg)
        expires_at = body.get("expires_at")
        if not isinstance(expires_at, int) or isinstance(expires_at, bool):
            msg = "the signed receipt carries no expiry"
            raise ReceiptRefusedError(msg)
        if self.now >= expires_at:
            msg = f"the receipt expired at {dt.datetime.fromtimestamp(expires_at, dt.UTC).isoformat()}"
            raise ReceiptRefusedError(msg)
        try:
            return Receipts.parse({key: body.get(key) for key in ("review", "clear", "colleague", "admin_approval")})
        except MalformedOwnerRequestError as exc:
            msg = f"the signed receipt cannot be read: {exc}"
            raise ReceiptRefusedError(msg) from exc

    def _verify(self, receipt: SignedReceipt) -> None:
        try:
            key = Ed25519PublicKey.from_public_bytes(self.public_key.read_bytes())
        except (OSError, ValueError) as exc:
            msg = f"the worker's receipt key cannot be read here ({type(exc).__name__}), so no receipt can be checked"
            raise ReceiptRefusedError(msg) from exc
        try:
            key.verify(base64.b64decode(receipt.signature, validate=True), DOMAIN + receipt.payload.encode())
        except (InvalidSignature, binascii.Error, ValueError) as exc:
            msg = "the receipt is not signed by the worker's key"
            raise ReceiptRefusedError(msg) from exc


def _body(payload: str) -> ReceiptBody:
    try:
        body = json.loads(payload)
    except ValueError as exc:
        msg = "the signed receipt cannot be read: it is not JSON"
        raise ReceiptRefusedError(msg) from exc
    if not isinstance(body, dict) or body.get("version") not in READABLE_VERSIONS:
        readable = " or ".join(str(version) for version in sorted(READABLE_VERSIONS))
        msg = f"the signed receipt cannot be read: it is not a version {readable} receipt"
        raise ReceiptRefusedError(msg)
    return body
