"""One fail-fast smoke of a person's whole path: registry, requester, answering, DM, factory address, credentials."""

from collections.abc import Iterator
from dataclasses import dataclass

from django.db import transaction

from teatree.core.answering.card_authority import card_answer_refusal
from teatree.core.backend_factory import messaging_from_overlay
from teatree.core.models import DeferredQuestion, OperatorIdentity, Session, Task, Ticket
from teatree.core.notify_targets import addressee_for, resolve_user_id
from teatree.loop.question_binding import is_question_addressee
from teatree.ops.models import Operator, UserSecret
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.user_secrets.personal_access import setup_link

_AI_KINDS = ("claude", "anthropic")
_CONNECTIONS = (("Slack", "slack"), ("Microsoft", "microsoft"), ("Notion", "notion"))


@dataclass(frozen=True, slots=True)
class Check:
    name: str
    detail: str
    ok: bool = True

    def line(self) -> str:
        return f"{'ok  ' if self.ok else 'FAIL'} {self.name}: {self.detail}"


def _forge_key(row: Operator) -> str:
    return f"gitlab:{row.gitlab_handle.casefold()}"


def _registry(row: Operator | None, handle: str) -> Check:
    if row is None or not row.active:
        return Check("registry", f"no active registry row for {handle}", ok=False)
    if row.user is None:
        return Check("registry", f"{row.gitlab_handle} is not invited: run `operators invite {handle}`", ok=False)
    held = {identity.key for identity in OperatorIdentity.objects.filter(user=row.user)}
    missing = [key for key in (_forge_key(row), f"slack:{row.slack_id}") if key not in held]
    if missing:
        return Check("registry", f"{row.gitlab_handle} lacks the identities {', '.join(missing)}", ok=False)
    return Check("registry", f"{row.gitlab_handle} is {row.role}, Slack {row.slack_id}, signs in as {row.user}")


def _requester(row: Operator) -> Check:
    addressee = addressee_for(Ticket(requested_by=_forge_key(row)), owner_id=resolve_user_id())
    where = f"a ticket they ask for sends its questions to Slack {addressee.user_id or 'nobody'}"
    return Check("requester", where, ok=addressee.user_id == row.slack_id)


def _answering(row: Operator, backend: object) -> Check:
    with transaction.atomic():
        ticket = Ticket.objects.create(requested_by=_forge_key(row))
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        question = DeferredQuestion.objects.create(question="smoke", audience="internal", parked_task=task)
        refusal = card_answer_refusal(question, _forge_key(row), admin=False, owner_id=resolve_user_id())
        on_slack = is_question_addressee(question, row.slack_id, backend)  # ty: ignore[invalid-argument-type]
        transaction.set_rollback(True)
    if refusal or not on_slack:
        return Check("answering", f"their own question is refused: {refusal or 'not on Slack'}", ok=False)
    return Check("answering", "they answer their own question, by tap or by reply")


def _delivery(row: Operator, backend: object) -> Check:
    channel = backend.open_dm(row.slack_id)  # ty: ignore[unresolved-attribute]
    return Check(
        "delivery", f"a direct message opens to Slack {row.slack_id}: {channel or 'refused'}", ok=bool(channel)
    )


def _target() -> Check:
    link = setup_link()
    if not link.startswith("https://"):
        return Check(
            "target",
            f"no https address is named for people to sign in at (operator_oauth_apps or CSRF_TRUSTED_ORIGINS): {link}",
            ok=False,
        )
    return Check("target", f"they sign in and connect their accounts at {link}")


def _credentials(row: Operator) -> Check:
    held = set(row.user_secrets.filter(state=UserSecret.State.ACTIVE).values_list("kind", flat=True))
    if not (ai := next((kind for kind in _AI_KINDS if kind in held), "")):
        return Check("credentials", "no AI credential is plugged: add one on /dash/me/secrets/", ok=False)
    connections = ", ".join(f"{name} {'connected' if kind in held else 'not connected'}" for name, kind in _CONNECTIONS)
    return Check("credentials", f"AI credential {ai}; {connections}")


def run(handle: str) -> Iterator[Check]:
    """The checks in order, stopping after the first that fails."""
    row = Operator.objects.filter(gitlab_handle__iexact=handle.strip()).select_related("user").first()
    first = _registry(row, handle)
    yield first
    if not first.ok or row is None:
        return
    backend = messaging_from_overlay(FACTORY_OVERLAY)
    for check in (_requester(row), _answering(row, backend), _delivery(row, backend), _target(), _credentials(row)):
        yield check
        if not check.ok:
            return
