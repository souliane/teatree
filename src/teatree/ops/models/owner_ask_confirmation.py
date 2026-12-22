"""The one home of "does this owner ask build yet": it builds only once an admin confirmed the factory's reading of it.

The factory writes its reading of an owner ask as a proposed ``RESTATEMENT`` version; an active admin's yes puts it in
force, which is the confirmation. Until then the ask's worker runs in the read-only ``restating`` phase, and every start
path asks this module: the dispatcher for the worker's phase, ``asks link`` and ``asks evidence`` for a refusal, the
card and direct-message settlement for the person's answer, and core's plan decision for the ask's row (registered in
``owner_ask_dispatch``). A second module that names ``RESTATEMENT`` is a second check; the one-home test refuses it.

An obligation is never confirmed, so its worker only reads and reports, and no plan decision is owed for it.
"""

import datetime as dt
import importlib
from dataclasses import dataclass
from enum import StrEnum

from django.db import transaction
from django.db.models import F, QuerySet

from teatree.core.backend_protocols import PrOpenState
from teatree.core.modelkit.answer_text import bare_answer
from teatree.core.models.acting_admin import acting_admin_for
from teatree.core.models.approval_dial import effective_decision
from teatree.core.models.approval_policy import Decision
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.pull_request import PullRequest
from teatree.ops.models.operator import Operator
from teatree.ops.models.owner_ask import Evidence, OwnerAsk, OwnerAskVersion
from teatree.ops.models.owner_ask_vocabulary import Actor, AskState, EventKind, RefKind, VersionKind, VersionStatus
from teatree.ops.models.owner_proof import NotOwnerProofError, OwnerProof
from teatree.owner_asks.owner_ask_pointer import ASKS_COMMAND, reply_note
from teatree.url_classify import find_merge_requests, find_pr_urls, repo_and_iid
from teatree.utils.forge import pull_request_url

BUILD_PHASE = "debugging"
RESTATING_PHASE = "restating"
#: What an agent builds with: reading and reporting (a note, a snippet, a file read back, a task) never needs the yes.
BUILD_EVIDENCE = (RefKind.FORGE_MR,)
CONFIRMED_BY = "confirmed by "
CONFIRM_LABEL = "yes, build it"
DROP_LABEL = "no, drop it"
_ADMIN = "slack:"
_SIGNED_IN = "operator:gitlab:"
_YES = frozenset({CONFIRM_LABEL, "yes"})
_NO = frozenset({DROP_LABEL, "no"})


class Answer(StrEnum):
    CONFIRM = "confirm"
    DROP = "drop"
    CORRECT = "correct"


@dataclass(frozen=True, slots=True)
class ConfirmedPlan:
    version: int
    reading: str
    confirmed_by: str
    confirmed_at: dt.datetime


@dataclass(frozen=True, slots=True)
class Correction:
    version: int
    reply: str


@dataclass(frozen=True, slots=True)
class Confirmation:
    ask: OwnerAsk

    @property
    def is_confirmed(self) -> bool:
        return self.ask.is_owner_ask and is_restatement(self.ask.in_force_version())

    @property
    def is_parked(self) -> bool:
        return self.ask.versions.filter(kind=VersionKind.RESTATEMENT, status=VersionStatus.PROPOSED).exists()

    def needs_proposal_answer(self, version: OwnerAskVersion) -> bool:
        if version.status != VersionStatus.PROPOSED:
            return False
        if not is_restatement(version):
            return True
        requests = _owned_requests(self.ask)
        urls = set(requests.recorded.values_list("url", flat=True)) | set(requests.named.values())
        forge = importlib.import_module("teatree.backends.loader")
        return not any(forge.pr_open_state(url) == PrOpenState.OPEN for url in sorted(urls))

    @property
    def restate_command(self) -> str:
        return (
            f'{ASKS_COMMAND} restate {self.ask.pk} --does "<what you will do>" '
            '--does-not "<what you will not do>" --touches "<tickets and repositories>"'
        )

    @property
    def build_refusal(self) -> str | None:
        if not self.ask.is_owner_ask or self.is_confirmed:
            return None
        return (
            f"ask:{self.ask.pk} is not confirmed: no active admin has said yes to the factory's reading of it, so "
            "nothing is built, branched, pushed or opened for it yet. "
            f"Write the reading with `{self.restate_command}`; the build starts only after the person confirms it"
        )

    @property
    def worker_phase(self) -> str:
        return BUILD_PHASE if self.is_confirmed else RESTATING_PHASE

    def evidence_refusal(self, kind: str, ref: str, *, delivers: bool) -> str | None:
        """Build evidence waits for the yes, except a merge request of the ask's own ticket read back as delivery."""
        if kind not in BUILD_EVIDENCE or (delivers and owns_merge_request(self.ask, ref)):
            return None
        return self.build_refusal

    def restate_delivers_on(self, kind: str, ref: str) -> bool:
        """On a restate's word the loop delivers only on a merge request the ask owns; an obligation on a file too."""
        if kind in BUILD_EVIDENCE:
            return owns_merge_request(self.ask, ref)
        return not self.ask.is_owner_ask

    @property
    def restate_refusal(self) -> str | None:
        if not self.ask.is_owner_ask:
            return f"ask:{self.ask.pk} is an obligation; a reading is written only for an ask given by the owner"
        if self.is_confirmed:
            in_force = self.ask.in_force_version().number
            return f"ask:{self.ask.pk} is confirmed at v{in_force}: one confirmation holds per version in force"
        if self.is_parked:
            return f"ask:{self.ask.pk} waits for the person's answer to a reading already written"
        return None

    @property
    def plan(self) -> ConfirmedPlan | None:
        if not self.is_confirmed:
            return None
        version = self.ask.in_force_version()
        accepted = self.ask.events.filter(kind=EventKind.VERSION_ACCEPTED).latest("pk")
        return ConfirmedPlan(
            version.number, version.text, accepted.observed.removeprefix(CONFIRMED_BY), accepted.created_at
        )

    @property
    def correction(self) -> Correction | None:
        declined = self.ask.versions.filter(
            kind=VersionKind.RESTATEMENT, status=VersionStatus.SUPERSEDED, accepted_proof_ref=""
        ).last()
        if declined is None:
            return None
        reply = self.ask.events.filter(kind=EventKind.VERSION_DECLINED, observed=f"v{declined.number}").latest("pk")
        return Correction(declined.number, f"{reply.ref_kind}:{reply.ref}")

    def propose(self, text: str, *, summary: str) -> OwnerAskVersion:
        return self.ask.propose_version(VersionKind.RESTATEMENT, text, author=Actor.AGENT, summary=summary)


def owner_said_yes_to(action_class: str) -> bool:
    """A start no confirmed reading covers runs only while its class resolves to auto on the approval dial."""
    return effective_decision(action_class) is Decision.AUTO_APPROVE


def owns_merge_request(ask: OwnerAsk, ref: str) -> bool:
    """Whether *ref* belongs to the ask's work or was named by an admin on a ticketless ask."""
    named = repo_and_iid(ref)
    if named is None:
        return False
    requests = _owned_requests(ask)
    return named in requests.named or any(
        repo_and_iid(url) == named for url in requests.recorded.values_list("url", flat=True)
    )


@dataclass(frozen=True, slots=True)
class _OwnedRequests:
    recorded: QuerySet[PullRequest]
    named: dict[tuple[str, int], str]


def _owned_requests(ask: OwnerAsk) -> _OwnedRequests:
    ticket = ask.ticket
    tickets = {ticket.pk} if ticket is not None else set()
    if ask.task is not None:
        tickets.add(ask.task.ticket_id)
    recorded = PullRequest.objects.filter(ticket_id__in=tickets)
    named = _merge_requests_the_owner_named(ask) if ticket is None and ask.is_owner_ask else {}
    return _OwnedRequests(recorded, named)


def _merge_requests_the_owner_named(ask: OwnerAsk) -> dict[tuple[str, int], str]:
    words = ask.messages.filter(asker__in=Operator.objects.admins(include_inactive=True)).exclude(
        pending_chat_injection=None
    )
    named: dict[tuple[str, int], str] = {}
    for text in words.values_list("pending_chat_injection__text", flat=True):
        for slug, number in find_merge_requests(text):
            named.setdefault((slug, number), pull_request_url("gitlab", slug, number))
        for url in find_pr_urls(text):
            if identity := repo_and_iid(url):
                named[identity] = url
    return named


def is_restatement(version: OwnerAskVersion) -> bool:
    return version.kind == VersionKind.RESTATEMENT


def reading_of(version: OwnerAskVersion) -> str:
    return version.text


def plan_decided(pk: int) -> bool | None:
    ask = OwnerAsk.objects.filter(pk=pk).first()
    return Confirmation(ask).is_confirmed if ask is not None and ask.is_owner_ask else None


def plan_remedy(pk: int) -> str:
    confirmation = Confirmation(OwnerAsk.objects.get(pk=pk))
    if confirmation.is_parked:
        return (
            f"ask:{pk} waits for an active admin's answer to the reading already written; it builds once they say yes"
        )
    return (
        f"ask:{pk} has no confirmed reading: write one with `{confirmation.restate_command}`; "
        "it builds once an active admin confirms it"
    )


def answer_of(text: str) -> Answer:
    """A bare yes confirms, a bare no drops; anything else, a yes with conditions included, is a correction."""
    said = bare_answer(text)
    if said in _YES:
        return Answer.CONFIRM
    return Answer.DROP if said in _NO else Answer.CORRECT


def confirmer_of(card: DeferredQuestion, proof: OwnerProof) -> str:
    """``slack:<id>`` of the admin whose answer settled *card*: a signed-in one in their own name, else the owner."""
    admin = acting_admin_for(card)
    if card.resolved_via != DeferredQuestion.ResolvedVia.OPERATOR:
        return admin
    if not admin.startswith(_SIGNED_IN):
        return f"{_ADMIN}{proof.slack_id}"
    signed_in = Operator.objects.admin_with_gitlab_handle(admin.removeprefix(_SIGNED_IN))
    return f"{_ADMIN}{signed_in.slack_id}" if signed_in is not None else admin


def _require_admin(confirmer: str) -> None:
    if not confirmer.startswith(_ADMIN) or confirmer.removeprefix(_ADMIN) not in Operator.objects.admin_slack_ids():
        msg = f"{confirmer or 'no one'} is not an active admin, so the reading stays unconfirmed"
        raise NotOwnerProofError(msg)


def _new_worker_slot(ask: OwnerAsk) -> None:
    OwnerAsk.objects.filter(pk=ask.pk).update(generation=F("generation") + 1)


def _confirm(version: OwnerAskVersion, proof: OwnerProof, confirmer: str) -> None:
    ask = version.ask
    said = f"{CONFIRMED_BY}{confirmer}"
    with transaction.atomic():
        version.accept(proof, observed=said)
        if ask.state == AskState.ASKED:
            ask.advance(AskState.PLANNED, Evidence(proof.kind, proof.ref, said), actor=Actor.OWNER)
        _new_worker_slot(ask)


def _drop(version: OwnerAskVersion, proof: OwnerProof) -> None:
    with transaction.atomic():
        version.decline(proof)
        version.ask.withdraw(proof)


def _correct(version: OwnerAskVersion, proof: OwnerProof, text: str) -> None:
    with transaction.atomic():
        version.decline(proof)
        version.ask.record_evidence(Evidence(proof.kind, proof.ref, reply_note(text)), actor=Actor.OWNER)
        _new_worker_slot(version.ask)


def accept_version(version: OwnerAskVersion, proof: OwnerProof, *, confirmer: str) -> None:
    """Put a proposed version in force on the owner's word; a restatement in force is the confirmation.

    Any other version replaces a confirmed reading, so the ask is unconfirmed again and its next worker restates.
    """
    if is_restatement(version):
        _require_admin(confirmer)
        _confirm(version, proof, confirmer)
        return
    was_confirmed = Confirmation(version.ask).is_confirmed
    version.accept(proof)
    if was_confirmed:
        _new_worker_slot(version.ask)


def settle(version: OwnerAskVersion, text: str, proof: OwnerProof, *, confirmer: str) -> None:
    _require_admin(confirmer)
    match answer_of(text):
        case Answer.CONFIRM:
            _confirm(version, proof, confirmer)
        case Answer.DROP:
            _drop(version, proof)
        case Answer.CORRECT:
            _correct(version, proof, text)
