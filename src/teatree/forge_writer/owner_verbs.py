"""The writer's approve, merge and note verbs: a person's act on a merge request, taken only at its live head."""

import json
import logging
from dataclasses import dataclass
from functools import partial
from typing import NoReturn
from urllib.parse import quote

import httpx

from teatree.backends.github.merge_queue import QueueStanding
from teatree.backends.github.merge_reads import merge_payload
from teatree.backends.gitlab.http_client import get_json_pages
from teatree.backends.gitlab.merge_request_approval import (
    MergeRequestApproval,
    MergeRequestNotOpenError,
    lagging_approval,
)
from teatree.backends.gitlab.merge_rpc import MERGE_COMMIT_METHODS, squashes_on_merge
from teatree.backends.gitlab.merge_trains import live_merge_text, merges_through_train, scanned_text_is_live, train_join
from teatree.backends.gitlab.review_drafts import pending_review_drafts
from teatree.config.repos_row import RepoAction, allows
from teatree.core.gates.merge_message_gate import scanned_merge_message
from teatree.core.merge.errors import MergePreconditionError
from teatree.core.pr_message import TEXT_CHANGED_SINCE_SCAN, PrMessage
from teatree.forge_client.gitlab_merge_request import notes
from teatree.forge_identity.introspect import api_get
from teatree.forge_writer.fingerprint import fingerprint
from teatree.forge_writer.github_owner import GitHubLiveMergeRequest, GitHubPersonStore
from teatree.forge_writer.guard import GuardedWrite, WriteGuard
from teatree.forge_writer.identity_kind import PERSON_IDENTITY_KIND
from teatree.forge_writer.owner_gate import (
    ColleagueGates,
    FactoryColleagueGates,
    HeadGates,
    LiveMergeRequest,
    OrderedApproveGates,
    ProductMergeGates,
    github_head_gates,
)
from teatree.forge_writer.owner_request import (
    PERSON_RUNG,
    OwnerRequest,
    Receipts,
    Verb,
    gitlab_person,
    is_product_repository,
)
from teatree.forge_writer.policy import Admitted
from teatree.forge_writer.receipt_seal import ReceiptCheck, ReceiptRefusedError
from teatree.forge_writer.rules.rest import refusal as rest_refusal
from teatree.forge_writer.transport import NoWriteTokenError, PinnedSender, may_have_gone_out
from teatree.forge_writer.user_fallback import UserFallbackStore, UserGrant
from teatree.forge_writes.bot_authored_repos import Authorship, factory_repo_authorship
from teatree.source_activity.actors import username
from teatree.types import RawAPIDict
from teatree.utils.github_merge_queue import joined_entry
from teatree.utils.gitlab_project_path import canonical_project_path
from teatree.utils.pr_ref import PrRef
from teatree.utils.run import CommandFailedError
from teatree.utils.write_landing import write_landed

NO_IDENTITY = "could not establish an approving identity"
_ITEMS = {"gitlab": "merge_requests", "github": "pulls"}

logger = logging.getLogger(__name__)


class OwnerRefusedError(ValueError):
    pass


class ActInterruptedError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class OwnerVerbs:
    pool: "UserFallbackStore | GitHubPersonStore"
    guard: WriteGuard
    api: str
    receipt_check: ReceiptCheck
    own_order_only: bool = False

    def perform(self, request: OwnerRequest) -> httpx.Response:
        path = canonical_project_path(request.project)
        item = f"{_ITEMS[request.forge]}/{request.iid}"
        if not path:
            self._refuse("", item, request, "not a canonical project path")
        if request.forge == "github" and request.verb is Verb.NOTE:
            self._refuse(path, item, request, "a GitHub comment goes through the guarded comment route, not this verb")
        if reason := rest_refusal(path, request.verb.value, forge=request.forge, owner_write=True):
            self._refuse(path, item, request, reason)
        grant = self._grant(path, item, request)
        live = self._read(path, item, request, grant)
        if (unchanged := self._already_done(request, live, grant)) is not None:
            return unchanged
        stored = self._stored(path, item, request)
        if (self.own_order_only or request.verb is Verb.NOTE) and not _ordered_by_them(request, stored):
            self._refuse(
                path, item, request, f"{request.account} gave no live order to {request.verb.order_action} here"
            )
        if request.verb is not Verb.NOTE:
            gates = self._gates(request, live, grant, stored)
            if reason := gates.first_refusal() or self._merge_shape_refusal(path, request, live, grant):
                self._refuse(path, item, request, reason)
        if request.forge == "gitlab" and request.verb is Verb.APPROVE:
            read = partial(get_json_pages, lambda endpoint: api_get(endpoint, grant.token, api=self.api))
            if reason := pending_review_drafts(read, quote(path, safe=""), request.iid):
                self._refuse(path, item, request, reason)
        admitted = Admitted(kind=request.verb.value, project_ref=path, item=item, lane="owner")
        guarded = GuardedWrite(
            admitted,
            path,
            self._payload(request),
            request.caller,
            identity=grant.label,
            written_as=_written_as(path, grant, stored),
        )
        sender = PinnedSender(self.api, self.pool, request.forge)
        return self._write(guarded, _Act(sender, admitted, request, grant, live, self.api))

    def _write(self, guarded: GuardedWrite, act: "_Act") -> httpx.Response:
        started: list[bool] = []

        def sending(body: object) -> httpx.Response:
            started.append(True)
            return act(body)

        try:
            return self.guard.write(guarded, sending)
        except Exception as exc:
            if started and may_have_gone_out(exc):
                msg = f"the {act.request.verb.value} stopped after it began sending ({type(exc).__name__})"
                raise ActInterruptedError(msg) from exc
            raise

    def _grant(self, path: str, item: str, request: OwnerRequest) -> UserGrant:
        try:
            grant = self.pool.grant()
        except NoWriteTokenError as exc:
            self._refuse(path, item, request, f"{NO_IDENTITY}: {exc}")
        if not self.pool.path_for(path):
            self._refuse(path, item, request, f"{NO_IDENTITY}: the owner pool does not list {path}")
        holder = self.pool.account if isinstance(self.pool, GitHubPersonStore) else grant.handle
        if holder.casefold() != request.account.casefold():
            reason = f"{NO_IDENTITY}: the owner pool holds {holder}, not {request.account}"
            self._refuse(path, item, request, reason)
        return grant

    def _read(
        self, path: str, item: str, request: OwnerRequest, grant: UserGrant
    ) -> "LiveMergeRequest | GitHubLiveMergeRequest":
        try:
            if request.forge == "github":
                return GitHubLiveMergeRequest.read(path, request.iid, grant.token)
            return LiveMergeRequest.read(path, request.iid, grant.token, api=self.api)
        except (httpx.HTTPError, TypeError, ValueError, CommandFailedError) as exc:
            reason = f"the merge request could not be read ({type(exc).__name__}), so no gate could be checked"
            self._refuse(path, item, request, reason)

    def _stored(self, path: str, item: str, request: OwnerRequest) -> Receipts:
        try:
            return self.receipt_check.opened(request)
        except ReceiptRefusedError as exc:
            self._refuse(path, item, request, str(exc))

    def _colleague_facts(
        self, path: str, item: str, request: OwnerRequest, stored: Receipts
    ) -> tuple[frozenset[str], int | None, str, bool, str, frozenset[str]]:
        if stored.colleague is None:
            self._refuse(path, item, request, "the signed receipt names no author facts, so no colleague can be told")
        facts = stored.colleague
        ours = frozenset(login.casefold() for login in facts.factory_logins)
        counted = frozenset(login.casefold() for login in facts.counted_approvers)
        return ours, facts.delivering_ticket, facts.consent, facts.renovate, facts.owner_order, counted

    def _gates(
        self,
        request: OwnerRequest,
        live: "LiveMergeRequest | GitHubLiveMergeRequest",
        grant: UserGrant,
        stored: Receipts,
    ) -> HeadGates:
        path = canonical_project_path(request.project)
        item = f"{_ITEMS[request.forge]}/{request.iid}"
        facts = self._colleague_facts(path, item, request, stored)
        if isinstance(live, GitHubLiveMergeRequest):
            return github_head_gates(live, request, grant.handle, stored, facts[0])
        if request.verb is Verb.MERGE and is_product_repository(path, forge=request.forge):
            return ProductMergeGates(live, request, grant.handle, stored, *facts)
        if request.verb is Verb.APPROVE and not allows(path, RepoAction.WRITE_AS_BOT, forge=request.forge):
            ours, _ticket, _consent, renovate, order, _counted = facts
            ordered = renovate or (bool(order.strip()) and live.author.casefold() in ours)
            approve = OrderedApproveGates if ordered else ColleagueGates
            return approve(live, request, grant.handle, stored, *facts)
        human = factory_repo_authorship(path, live.author, facts[0], forge=request.forge) is Authorship.HUMAN_AUTHORED
        # The owner's own merge request keeps the head gates: their author check refuses both verbs.
        if not human or live.author.casefold() == grant.handle:
            return HeadGates(live, request, grant.handle, stored, facts[0])
        if request.verb is Verb.MERGE:
            self._refuse(path, item, request, "a person wrote this merge request, so a person merges it")
        return FactoryColleagueGates(live, request, grant.handle, stored, *facts)

    def _merge_shape_refusal(
        self, path: str, request: OwnerRequest, live: "LiveMergeRequest | GitHubLiveMergeRequest", grant: UserGrant
    ) -> str:
        if request.verb is not Verb.MERGE or request.merge.squash or isinstance(live, GitHubLiveMergeRequest):
            return ""
        method = (_read_object(f"projects/{quote(path, safe='')}", grant.token, api=self.api) or {}).get("merge_method")
        if method not in MERGE_COMMIT_METHODS:
            return f"the merge method of {path} is {method or 'unreadable'}, which lands no merge commit"
        squashing = squashes_on_merge(live.detail)
        return "the merge request squashes on merge, so no merge commit can land" if squashing else ""

    @staticmethod
    def _already_done(
        request: OwnerRequest, live: "LiveMergeRequest | GitHubLiveMergeRequest", grant: UserGrant
    ) -> httpx.Response | None:
        if request.verb is Verb.APPROVE and live.head == request.head and grant.handle in live.approvers_at_head():
            return httpx.Response(200, json={"already_approved": True, "account": grant.handle})
        if request.verb is Verb.MERGE and live.merged_at(request.head):
            return httpx.Response(200, json={"already_merged": True, "sha": request.head, "state": "merged"})
        if request.verb is Verb.NOTE and _has_note(live, grant.handle, request.note):
            return httpx.Response(200, json={"already_posted": True, "account": grant.handle})
        return None

    def _refuse(
        self, path: str, item: str, request: OwnerRequest, reason: str, *, error: type[ValueError] = OwnerRefusedError
    ) -> NoReturn:
        self.guard.refused(project=path, item=item, kind=request.verb.value, caller=request.caller, reason=reason)
        raise error(reason)

    @staticmethod
    def _payload(request: OwnerRequest) -> RawAPIDict:
        if request.forge == "github":
            return _github_payload(request)
        if request.verb is Verb.NOTE:
            return {"body": request.note}
        if request.verb is Verb.APPROVE:
            return {"sha": request.head, **({"note": request.note} if request.note else {})}
        options = request.merge
        messages = {"merge_commit_message": options.merge_commit_message}
        if options.squash:
            messages["squash_commit_message"] = options.squash_commit_message
        return {"sha": request.head, "squash": options.squash, **{key: text for key, text in messages.items() if text}}


def github_endpoint(admitted: Admitted, verb: str) -> tuple[str, str]:
    """The method and endpoint of a person's *verb* on the pull request the write was admitted for."""
    pull = f"repos/{admitted.project_ref}/{admitted.item}"
    return ("PUT", f"{pull}/merge") if verb == "merge" else ("POST", f"{pull}/reviews")


@dataclass(frozen=True, slots=True)
class _Act:
    sender: PinnedSender
    admitted: Admitted
    request: OwnerRequest
    grant: UserGrant
    live: "LiveMergeRequest | GitHubLiveMergeRequest"
    api: str

    def __call__(self, body: object) -> httpx.Response:
        fields = dict(body) if isinstance(body, dict) else {}
        if self.request.forge == "github":
            if self.request.verb is Verb.MERGE:
                return self._github_merge(fields)
            method, endpoint = github_endpoint(self.admitted, self.request.verb.value)
            return self.sender.send(self.admitted, method, endpoint, fields)
        project_path = f"projects/{quote(self.admitted.project_ref, safe='')}"
        base = f"{project_path}/{self.admitted.item}"
        if self.request.verb is Verb.MERGE:
            return self._merge(base, fields)
        if self.request.verb is Verb.NOTE:
            return self.sender.send(self.admitted, "POST", f"{base}/notes", fields)
        note = fields.pop("note", "")

        def noted_approval(endpoint: str, payload: RawAPIDict | None = None) -> httpx.Response:
            if note and not _has_note(self.live, self.grant.handle):
                posted = self.sender.send(self.admitted, "POST", f"{base}/notes", {"body": note})
                if not write_landed(posted.status_code):
                    return posted
            return self.sender.send(self.admitted, "POST", endpoint, payload or {})

        try:
            approved = MergeRequestApproval(project_path, self.request.iid, self.request.head).send(
                noted_approval, read=lambda: self._detail_now(base)
            )
        except MergeRequestNotOpenError as closed:
            return httpx.Response(409, json={"error": str(closed)})
        if write_landed(approved.status_code):
            self._note_read_back(base)
        return approved

    def _detail_now(self, base: str) -> RawAPIDict:
        """The merge request read again right before its note and approval, after the gates read it."""
        if (detail := _read_object(base, self.grant.token, api=self.api)) is None:
            msg = "the merge request could not be read right before the approval"
            raise MergeRequestNotOpenError(msg)
        return detail

    def _merge(self, base: str, fields: RawAPIDict) -> httpx.Response:
        project = f"projects/{quote(self.admitted.project_ref, safe='')}"
        if merges_through_train(_read_object(project, self.grant.token, api=self.api)):
            if refused := self._join_refusal():
                return httpx.Response(httpx.codes.PRECONDITION_FAILED, json={"message": refused})
            endpoint, payload = train_join(
                project, self.request.iid, sha=self.request.head, squash=self.request.merge.squash
            )
            return self.sender.send(self.admitted, "POST", endpoint, payload)
        return self.sender.send(self.admitted, "PUT", f"{base}/merge", fields)

    def _github_merge(self, fields: RawAPIDict) -> httpx.Response:
        """A base branch that merges through a queue is joined at the head, as a train is joined; any other merges."""
        standing = QueueStanding.read(self.admitted.project_ref, self.request.iid, token=self.grant.token)
        if standing is None:
            unread = "the merge queue standing could not be read"
            return httpx.Response(httpx.codes.PRECONDITION_FAILED, json={"message": unread})
        if not standing.queued_branch:
            method, endpoint = github_endpoint(self.admitted, Verb.MERGE.value)
            return self.sender.send(self.admitted, method, endpoint, fields)
        live, scanned = live_merge_text(self.live.detail), self.request.merge.merge_commit_message
        if refused := standing.refusal(self.request.head, live_text=live, scanned_text=scanned) or self._join_refusal():
            return httpx.Response(httpx.codes.PRECONDITION_FAILED, json={"message": refused})
        return self._join_queue(standing)

    def _join_queue(self, standing: QueueStanding) -> httpx.Response:
        if standing.entry_id:
            return httpx.Response(httpx.codes.ACCEPTED, json={"merge_queue_entry": standing.car})
        joined = self.sender.send(self.admitted, "POST", "graphql", standing.join_document(self.request.head))
        if not write_landed(joined.status_code):
            return joined
        if entry := joined_entry(joined.text):
            return httpx.Response(httpx.codes.ACCEPTED, json={"merge_queue_entry": {"id": entry}})
        return httpx.Response(httpx.codes.UNPROCESSABLE_ENTITY, json={"message": joined.text})

    def _join_refusal(self) -> str:
        """Why a train or queue join is refused: the live text is not the scanned one, or the scan refuses it."""
        if not scanned_text_is_live(self.live.detail, self.request.merge.merge_commit_message):
            return TEXT_CHANGED_SINCE_SCAN
        return self._scan_refusal()

    def _scan_refusal(self) -> str:
        title, description = self.live.detail.get("title"), self.live.detail.get("description") or ""
        ref = PrRef(slug=self.request.project, pr_id=self.request.iid, host_kind=self.request.forge)
        try:
            scanned_merge_message(ref, PrMessage(title=str(title or ""), body=str(description)))
        except MergePreconditionError as refused:
            return str(refused)
        return ""

    def _note_read_back(self, base: str) -> None:
        """Log an approval GitLab took that does not read back; it stays landed."""
        try:
            approvals = api_get(f"{base}/approvals", self.grant.token, api=self.api).json()
        except (httpx.HTTPError, ValueError) as unread:
            logger.warning("approval on %s landed; %s", base, lagging_approval(type(unread)))
            return
        entries = approvals.get("approved_by") if isinstance(approvals, dict) else None
        approvers = {username(entry.get("user")).casefold() for entry in entries or [] if isinstance(entry, dict)}
        if self.grant.handle not in approvers:
            logger.warning("approval on %s landed; %s", base, lagging_approval())


def _github_payload(request: OwnerRequest) -> RawAPIDict:
    """A person's approving review of exactly the head, or the merge bound to it with the scanned text."""
    if request.verb is Verb.APPROVE:
        return {"commit_id": request.head, "event": "APPROVE", **({"body": request.note} if request.note else {})}
    options = request.merge
    return merge_payload(
        request.head, options.merge_commit_message, squash_title=options.squash_commit_message, squash=options.squash
    )


def _read_object(endpoint: str, token: str, *, api: str) -> RawAPIDict | None:
    try:
        body = api_get(endpoint, token, api=api).json()
    except (httpx.HTTPError, ValueError):
        return None
    return body if isinstance(body, dict) else None


def _has_note(live: LiveMergeRequest, handle: str, body: str | None = None) -> bool:
    return any(
        username(note.get("author")).casefold() == handle and body in {None, note.get("body")}
        for note in notes(live.discussions)
    )


def _ordered_by_them(request: OwnerRequest, receipts: Receipts) -> bool:
    return receipts.colleague is not None and gitlab_person(request.account) in receipts.colleague.ordered_by


def _ordered_by(receipts: Receipts) -> dict[str, str]:
    order = receipts.colleague.owner_order if receipts.colleague else ""
    return {"owner_order": order} if order else {}


def _written_as(path: str, grant: UserGrant, receipts: Receipts) -> str:
    return json.dumps(
        {
            "identity_kind": PERSON_IDENTITY_KIND,
            "account": grant.handle,
            "rung": PERSON_RUNG,
            "fingerprint": fingerprint(grant.token),
            "project": path,
            "grant": grant.ref,
            "receipts": {
                "review": receipts.review.id if receipts.review else None,
                "clear": receipts.clear.id if receipts.clear else None,
                **({"consent": receipts.colleague.consent} if receipts.colleague else {}),
                **_ordered_by(receipts),
            },
        },
        sort_keys=True,
    )
