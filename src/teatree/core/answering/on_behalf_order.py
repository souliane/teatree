"""An admin's own verified Slack order to post or approve in their name is itself the authorization: the one record.

The sender comes from the Slack event the listener stored, never from the words, and only an admin with a registered
GitLab login is recorded; quoted or forwarded lines name nothing. Each act on each merge request the order refers to
becomes one unconsumed ``OnBehalfApproval`` naming that admin and that message, spent by the one post or approval it
authorizes. What the order refers to is what their own words link, else what their own earlier messages in the same
thread link, a Slack message link standing for the merge requests that message names.
"""

import logging
from collections.abc import Iterable
from dataclasses import dataclass, field

from django.db import transaction
from django.db.models import Q, QuerySet

from teatree.core.answering.coordinator_actions import unquoted_words
from teatree.core.answering.linked_message import linked_message, permalinks_in
from teatree.core.answering.owner_grant_scope import merge_order_subjects
from teatree.core.backend_protocols import MessageReader, MessagingBackend
from teatree.core.modelkit.gate_registry import get_resolver
from teatree.core.modelkit.merge_order import (
    Act,
    MergeOrder,
    OnBehalfOrder,
    named_links,
    on_behalf_order,
    revokes_order,
)
from teatree.core.models.auto_review_dispatch import AutoReviewDispatch
from teatree.core.models.on_behalf_approval import ORDER_SOURCE, OnBehalfApproval, canonical_on_behalf_target
from teatree.core.models.on_behalf_consent import person_of
from teatree.core.models.operator_identity import OperatorIdentity, identity_key
from teatree.core.models.pending_chat_injection import PendingChatInjection
from teatree.core.models.ticket_start_record import StartSource, approve_start_once
from teatree.core.publishing.forge_head import ForgeHeadUnreadableError, read_forge_head
from teatree.types import AskerLevel
from teatree.url_classify import is_gitlab_mr_url
from teatree.utils.url_slug import pr_ref_from_url

logger = logging.getLogger(__name__)

#: The acts this record authorizes; a merge is the approval-gate grant the listener's merge order records.
AUTHORIZED_ACTS = frozenset({Act.POST, Act.APPROVE})


@dataclass(frozen=True, slots=True)
class AdminOrder:
    sender: str
    channel: str
    ts: str
    thread_ts: str
    text: str

    @property
    def source(self) -> str:
        return f"{ORDER_SOURCE}{self.channel}:{self.ts}"

    @property
    def by(self) -> str:
        return f"admin-slack:{self.sender}:{self.channel}:{self.ts}"


@dataclass(frozen=True, slots=True)
class OrderRecord:
    """What one order recorded: who it acts as, on which merge requests, which acts; ``reply`` is what they are told."""

    approver: str
    acts: frozenset[Act]
    targets: tuple[str, ...] = ()
    reply: str = ""


@dataclass(frozen=True, slots=True)
class ThreadLinks:
    """The links an order may take from its thread, those only shown back, and whether others' words supplied any."""

    own: MergeOrder = field(default_factory=MergeOrder)
    shown_back: tuple[str, ...] = ()
    from_others: bool = False


def authorize_on_behalf(target: str, acts: Iterable[str], approver: str, *, source: str = "") -> list[OnBehalfApproval]:
    """One unconsumed authorization per act on *target* as *approver*; the same *source* records it once."""
    rows: list[OnBehalfApproval] = []
    with transaction.atomic():
        for act in sorted(set(acts)):
            clean = canonical_on_behalf_target(target, action=act)
            same = OnBehalfApproval.objects.filter(target=clean, action=act, approver_id=approver, source=source)
            existing = same.first() if source else None
            rows.append(existing or OnBehalfApproval.record(clean, act, approver, source=source))
    return rows


def consents(target: str, action: str, *, ordered: bool = False) -> QuerySet[OnBehalfApproval]:
    """The live consents for *action* on *target*; *ordered* keeps those an admin's Slack message recorded."""
    rows = OnBehalfApproval.objects.for_action(target, action)
    return rows.filter(source__startswith=ORDER_SOURCE) if ordered else rows


def consenting_people(target: str, action: str, *, typed_as: str | None = None) -> list[str]:
    """The GitLab key of each person whose live consent may act for *action* on *target*, each person once.

    A person's own Slack order acts as that person. A consent typed on a command line acts only as *typed_as* (the
    factory owner) when it is given; ``None`` is the operator's own sign-in route, which acts only through that
    person's own grant. Spellings of one registered person (bare handle, Slack id,
    ``gitlab:<handle>``) are one consent; a spelling no registered person matches stays as written.
    """
    people: set[str] = set()
    for approver, source in consents(target, action).values_list("approver_id", "source"):
        person = person_of(approver)
        if source.startswith(ORDER_SOURCE) or typed_as is None or person == typed_as:
            people.add(person)
    return sorted(people)


def admin_forge_key(sender: str, backend: object) -> str:
    """The ``gitlab:<handle>`` an admin's Slack id acts as; ``""`` for anyone else or an admin with no GitLab login."""
    try:
        rank = get_resolver("asker_level")(sender, backend)
    except KeyError:
        return ""
    if rank != AskerLevel.ADMIN:
        return ""
    try:
        return OperatorIdentity.objects.active().person_key(identity_key("slack", sender))
    except ValueError:
        return ""


def record_admin_order(overlay: str, backend: MessagingBackend, order: AdminOrder) -> OrderRecord | None:
    """Record the authorizations an admin's order gives; ``None`` when the words order nothing or they are no admin."""
    words = unquoted_words(order.text)
    if revokes_order(words) and (approver := admin_forge_key(order.sender, backend)):
        withdrawn = OnBehalfApproval.revoke_orders(approver)
        return OrderRecord(approver, frozenset(), reply=f"Withdrawn: {withdrawn} standing authorization(s) of yours.")
    asked = on_behalf_order(words)
    if asked is None or not (acts := asked.acts & AUTHORIZED_ACTS):
        return None
    if not (approver := admin_forge_key(order.sender, backend)):
        return None
    found = order_targets(overlay, backend, order, asked)
    if not (targets := found.own.urls):
        return OrderRecord(approver, acts, reply=_nothing_recorded(found.shown_back))
    actions = {*acts, *(("reply_to_discussion",) if Act.POST in acts else ())}
    with transaction.atomic():
        for target in targets:
            authorize_on_behalf(target, actions, approver, source=order.source)
    for target in targets:
        start_review(overlay, target, by=order.by)
    logger.info("Admin order %s authorizes %s as %s on %s", order.source, sorted(acts), approver, ", ".join(targets))
    listed = f"Acting in your name on exactly: {', '.join(targets)}." if found.from_others else ""
    return OrderRecord(approver, asked.acts, targets, reply=listed)


def start_review(overlay: str, url: str, *, by: str) -> None:
    """Approve the start of the review of *url* for the admin who asked for it and arm it at the live head.

    The review records the verdict an approval needs, and its post is the order's own authorization, so it runs in
    every posture. A head the forge does not tell leaves the start approved for the next review scan.
    """
    if (ref := pr_ref_from_url(url)) is None:
        return
    ticket = AutoReviewDispatch.reviewer_ticket(slug=ref.slug, pr_id=ref.pr_id, pr_url=url, overlay=overlay)
    approve_start_once(ticket, by=by, source=StartSource.ADMIN_MESSAGE, overriding_never=True)
    try:
        head = read_forge_head(url).head_sha
    except ForgeHeadUnreadableError:
        logger.warning("The head of %s could not be read, so its review starts at the next scan", url)
        return
    AutoReviewDispatch.enqueue(slug=ref.slug, pr_id=ref.pr_id, head_sha=head, pr_url=url, overlay=overlay)


def _nothing_recorded(written_by_others: tuple[str, ...]) -> str:
    if not written_by_others:
        return (
            "No authorization recorded: your message and your earlier messages in this thread link no merge request. "
            "Reply with the merge request link."
        )
    return (
        "To confirm: the message you linked names "
        f"{', '.join(written_by_others)}. Reply with the links of the ones I should act on in your name."
    )


def order_targets(overlay: str, backend: MessageReader, order: AdminOrder, asked: OnBehalfOrder) -> ThreadLinks:
    """The merge requests *order* refers to, those only shown back to them, and whether others' words supplied them.

    Their own words come first, then their own earlier messages in the thread with the Slack messages they link.
    """
    if asked.named.urls or asked.named.iids:
        subjects = merge_order_subjects(overlay, order.channel, order.thread_ts, asked.named).urls
        return ThreadLinks(MergeOrder(urls=_merge_requests(subjects)))
    linked = _thread_links(backend, order)
    if linked.own.urls:
        subjects = merge_order_subjects(overlay, order.channel, order.thread_ts, linked.own).urls
        return ThreadLinks(MergeOrder(urls=_merge_requests(subjects)), from_others=linked.from_others)
    bound = _merge_requests(merge_order_subjects(overlay, order.channel, order.thread_ts, MergeOrder()).urls)
    return ThreadLinks(MergeOrder(urls=bound), () if bound else _merge_requests(linked.shown_back))


def _merge_requests(urls: Iterable[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(url for url in urls if is_gitlab_mr_url(url)))


def _thread_links(backend: MessageReader, order: AdminOrder) -> ThreadLinks:
    """The links in the sender's earlier messages of this thread, a linked message standing for the links it holds.

    A linked message someone else wrote counts only as a person typed it: unedited, from no app or bot, with no file,
    every link showing its own address, and its blocks and attachments linking nothing more. Any other is shown back.
    """
    if not order.thread_ts:
        return ThreadLinks()
    earlier = (
        PendingChatInjection.objects.filter(channel=order.channel, user_id=order.sender)
        .filter(Q(slack_ts=order.thread_ts) | Q(thread_ts=order.thread_ts))
        .exclude(slack_ts=order.ts)
        .order_by("slack_ts")
        .values_list("text", flat=True)
    )
    own: list[str] = []
    shown_back: list[str] = []
    from_others = False
    for text in earlier:
        words = unquoted_words(text)
        own += _links_in(words)
        for permalink in permalinks_in(words):
            linked = linked_message(backend, permalink)
            links = _links_in(unquoted_words(linked.text))
            if linked.author == order.sender:
                own += links
            elif linked.taken_as_written:
                own += links
                from_others = from_others or bool(links)
            else:
                shown_back += links
    return ThreadLinks(MergeOrder(urls=tuple(dict.fromkeys(own))), tuple(dict.fromkeys(shown_back)), from_others)


def _links_in(text: str) -> list[str]:
    return list(named_links(text).urls)
