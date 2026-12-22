"""What a caller says to the writer's approve and merge verbs: the merge request, the head, the signed receipt."""

import hashlib
import json
from dataclasses import asdict, dataclass, field, fields, replace
from enum import StrEnum
from typing import Self, TypeGuard

from teatree.forge_writer.ledger import COMMIT_ID, RUN_ID_LIMIT, Caller
from teatree.forge_writer.rules.ruled import UNPARSEABLE_REMOTE, project_of_remote, ruled_when_read
from teatree.git_sha import is_full_git_sha
from teatree.types import RawAPIDict
from teatree.utils.forge import FORGES
from teatree.utils.gitlab_project_path import canonical_project_path, project_of_item_url

MERGE_SAFE = "merge_safe"
PERSON_RUNG = 4


def gitlab_person(handle: str) -> str:
    return f"gitlab:{handle.casefold()}"


def text_digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class Verb(StrEnum):
    APPROVE = "approve"
    MERGE = "merge"
    NOTE = "note"

    @property
    def order_action(self) -> str:
        return "post_comment" if self is Verb.NOTE else self.value


def product_repository_when_read(ref: str, *, forge: str = "gitlab") -> bool | None:
    """Whether *ref*, in any spelling of a project, is a product repository, or ``None`` when that cannot be read."""
    project = canonical_project_path(ref) or project_of_item_url(ref) or project_of_remote(ref)
    return None if project in {"", UNPARSEABLE_REMOTE} else ruled_when_read(project, forge=forge)


def is_product_repository(ref: str, *, forge: str = "gitlab") -> bool:
    """Whether *ref* is a product repository; what names no project, or a class that cannot be read, counts as one."""
    return product_repository_when_read(ref, forge=forge) is not False


class MalformedOwnerRequestError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class ReviewReceipt:
    id: int
    verdict: str
    head: str
    reviewer: str


@dataclass(frozen=True, slots=True)
class ClearReceipt:
    id: int
    head: str
    live: bool


@dataclass(frozen=True, slots=True)
class ColleagueFacts:
    """What the worker knows of a product merge request's author side: our own logins and our delivering ticket."""

    factory_logins: tuple[str, ...]
    delivering_ticket: int | None
    consent: str = ""
    renovate: bool = False
    owner_order: str = ""
    counted_approvers: tuple[str, ...] = ()
    ordered_by: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Receipts:
    review: ReviewReceipt | None = None
    clear: ClearReceipt | None = None
    colleague: ColleagueFacts | None = None
    admin_approval: str = ""

    @classmethod
    def parse(cls, raw: object) -> Self:
        given = _object(raw, "the receipts")
        review, clear = _review_receipt(given.get("review")), _clear_receipt(given.get("clear"))
        admin_approval = given.get("admin_approval") or ""
        if not isinstance(admin_approval, str):
            msg = "the admin approval is text"
            raise MalformedOwnerRequestError(msg)
        return cls(review, clear, _colleague_facts(given.get("colleague")), admin_approval)


@dataclass(frozen=True, slots=True)
class SignedReceipt:
    """The verdict and the clearance as the worker signed them; the writer acts only on what it can verify."""

    payload: str
    signature: str

    @classmethod
    def parse(cls, raw: object) -> Self | None:
        if raw is None:
            return None
        if not isinstance(raw, dict) or set(raw) != {"payload", "signature"}:
            msg = "the receipt is a JSON object with exactly a payload and a signature"
            raise MalformedOwnerRequestError(msg)
        payload, signature = raw["payload"], raw["signature"]
        if not (isinstance(payload, str) and isinstance(signature, str)):
            msg = "the payload and the signature of the receipt are strings"
            raise MalformedOwnerRequestError(msg)
        return cls(payload, signature)


@dataclass(frozen=True, slots=True)
class MergeOptions:
    merge_commit_message: str = ""
    squash_commit_message: str = ""
    squash: bool = True


@dataclass(frozen=True, slots=True)
class OwnerRequest:
    verb: Verb
    project: str
    iid: int
    head: str
    account: str
    receipt: SignedReceipt | None = None
    run: str = ""
    note: str = ""
    merge: MergeOptions = field(default_factory=MergeOptions)
    forge: str = "gitlab"

    @property
    def sealed_text(self) -> str:
        """The digest of the free text this act sends, which its receipt is signed for."""
        if self.verb is Verb.MERGE:
            options = self.merge
            return text_digest(
                json.dumps([options.merge_commit_message, options.squash_commit_message, options.squash])
            )
        return text_digest(self.note)

    @property
    def caller(self) -> Caller:
        return Caller(self.run[:RUN_ID_LIMIT], head_sha=self.head)

    def as_body(self) -> RawAPIDict:
        return {key: value for key, value in asdict(self).items() if key != "verb"}

    @classmethod
    def parse(cls, verb: Verb, raw: object) -> Self:
        raw = _object(raw, "the request")
        iid, project, head, account = raw.get("iid"), raw.get("project"), raw.get("head"), raw.get("account")
        if not _whole(iid) or iid < 1:
            msg = "the iid is a positive whole number"
            raise MalformedOwnerRequestError(msg)
        if not (isinstance(project, str) and isinstance(head, str) and isinstance(account, str)) or not (
            project and head and account
        ):
            msg = "the project, the head and the account are non-empty strings"
            raise MalformedOwnerRequestError(msg)
        if not COMMIT_ID.fullmatch(head):
            msg = "the head is a commit id of 7 to 40 lowercase hex digits"
            raise MalformedOwnerRequestError(msg)
        run, note = raw.get("run", ""), raw.get("note", "")
        if not isinstance(run, str) or not isinstance(note, str):
            msg = "the run and the note are strings"
            raise MalformedOwnerRequestError(msg)
        if verb is Verb.NOTE and not note.strip():
            msg = "a note request carries the note to post"
            raise MalformedOwnerRequestError(msg)
        forge = raw.get("forge", "gitlab")
        if forge not in FORGES:
            msg = f"the forge is one of {', '.join(sorted(FORGES))}"
            raise MalformedOwnerRequestError(msg)
        return cls(
            verb=verb,
            project=project,
            iid=iid,
            head=head,
            account=account,
            receipt=SignedReceipt.parse(raw.get("receipt")),
            run=run,
            note=note,
            merge=_merge_options(raw.get("merge", {})),
            forge=forge,
        )


@dataclass(frozen=True, slots=True)
class MergeRecordRequest:
    """A merge a person did by hand, named for the writer to check against the forge and record."""

    project: str
    iid: int
    merged_sha: str
    recorded_by: str
    run: str = ""

    def as_body(self) -> RawAPIDict:
        return asdict(self)

    @classmethod
    def parse(cls, raw: object) -> Self:
        raw = _object(raw, "the request")
        project, iid, sha, by, run = (raw.get(key) for key in ("project", "iid", "merged_sha", "recorded_by", "run"))
        if not _whole(iid) or iid < 1:
            msg = "the iid is a positive whole number"
            raise MalformedOwnerRequestError(msg)
        if not (isinstance(project, str) and project and isinstance(by, str) and by.strip()):
            msg = "the project and who recorded the merge are non-empty strings"
            raise MalformedOwnerRequestError(msg)
        if not (isinstance(sha, str) and is_full_git_sha(sha)):
            msg = "the merged sha is a full commit id of 40 lowercase hex digits"
            raise MalformedOwnerRequestError(msg)
        if run is not None and not isinstance(run, str):
            msg = "the run is a string"
            raise MalformedOwnerRequestError(msg)
        return cls(project, iid, sha, by.strip(), (run or "")[:RUN_ID_LIMIT])


def _object(raw: object, noun: str) -> RawAPIDict:
    if not isinstance(raw, dict):
        msg = f"{noun} is a JSON object"
        raise MalformedOwnerRequestError(msg)
    return raw


def _whole(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _texts(value: object) -> TypeGuard[list[str]]:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _receipt_fields(raw: object, kind: type[ReviewReceipt] | type[ClearReceipt]) -> RawAPIDict:
    names = [item.name for item in fields(kind)]
    given = _object(raw, f"a {kind.__name__}")
    if set(given) != set(names):
        msg = f"a {kind.__name__} carries exactly {', '.join(names)}"
        raise MalformedOwnerRequestError(msg)
    return given


def _review_receipt(raw: object) -> ReviewReceipt | None:
    if raw is None:
        return None
    given = _receipt_fields(raw, ReviewReceipt)
    number, verdict, head, reviewer = given["id"], given["verdict"], given["head"], given["reviewer"]
    if not (_whole(number) and isinstance(verdict, str) and isinstance(head, str) and isinstance(reviewer, str)):
        msg = "a ReviewReceipt carries a whole id and the verdict, head and reviewer as text"
        raise MalformedOwnerRequestError(msg)
    return ReviewReceipt(number, verdict, head, reviewer)


def _clear_receipt(raw: object) -> ClearReceipt | None:
    if raw is None:
        return None
    given = _receipt_fields(raw, ClearReceipt)
    number, head, live = given["id"], given["head"], given["live"]
    if not (_whole(number) and isinstance(head, str) and isinstance(live, bool)):
        msg = "a ClearReceipt carries a whole id, the head as text and live as a boolean"
        raise MalformedOwnerRequestError(msg)
    return ClearReceipt(number, head, live)


def _colleague_facts(raw: object) -> ColleagueFacts | None:
    if raw is None:
        return None
    given = _object(raw, "the colleague facts")
    logins, ticket, consent = given.get("factory_logins"), given.get("delivering_ticket"), given.get("consent", "")
    renovate, order = given.get("renovate"), given.get("owner_order", "")
    counted, ordered_by = given.get("counted_approvers", []), given.get("ordered_by", [])
    if not (
        _texts(logins)
        and (ticket is None or _whole(ticket))
        and isinstance(consent, str)
        and isinstance(order, str)
        and isinstance(renovate, bool)
        and _texts(counted)
        and _texts(ordered_by)
    ):
        msg = (
            "the colleague facts carry the factory logins as a list of text, the delivering ticket as a whole id, "
            "the owner consent and order as text, the renovate flag as a boolean, "
            "and the counted approvers and the people who ordered the act as lists of text"
        )
        raise MalformedOwnerRequestError(msg)
    return ColleagueFacts(tuple(logins), ticket, consent, renovate, order, tuple(counted), tuple(ordered_by))


def _merge_options(raw: object) -> MergeOptions:
    try:
        options = replace(MergeOptions(), **_object(raw, "the merge options"))
    except TypeError as exc:
        msg = "the merge options are merge_commit_message, squash_commit_message and squash"
        raise MalformedOwnerRequestError(msg) from exc
    if not all(isinstance(text, str) for text in (options.merge_commit_message, options.squash_commit_message)):
        msg = "the commit messages are strings"
        raise MalformedOwnerRequestError(msg)
    if not isinstance(options.squash, bool):
        msg = "the squash flag is a boolean"
        raise MalformedOwnerRequestError(msg)
    return options
