"""A person's own note, approval or merge through the forge writer, each order used for one act."""

from collections.abc import Callable
from dataclasses import dataclass

import httpx

from teatree.approvals.owner_receipts import signed
from teatree.approvals.person_orders import spend
from teatree.core.models.on_behalf_approval import OnBehalfApproval, canonical_on_behalf_target
from teatree.core.models.on_behalf_consent import Consent
from teatree.forge_writer.owner_request import OwnerRequest
from teatree.forge_writer.relay import (
    ForgeWriterNoAnswerError,
    ForgeWriterRefusedError,
    ForgeWriterRelay,
    ForgeWriterUnavailableError,
)
from teatree.utils.write_landing import write_landed


def writer_answer(request: OwnerRequest, send: Callable[[], httpx.Response]) -> tuple[str, int]:
    """The writer's answer to a person's act as ``(message, exit code)``; a refusal or no writer reached wrote none."""
    try:
        response = send()
    except ForgeWriterRefusedError as refused:
        return str(refused), 1
    except ForgeWriterNoAnswerError as unanswered:
        return f"{unanswered}; the {request.verb} may have been made", 1
    except (ForgeWriterUnavailableError, httpx.HTTPError) as unreachable:
        return f"the forge writer could not be reached ({type(unreachable).__name__}); nothing was written", 1
    if not write_landed(response.status_code):
        return f"the forge writer answered HTTP {response.status_code} to the {request.verb}", 1
    return f"OK approved !{request.iid}", 0


@dataclass(frozen=True, slots=True)
class PersonAct:
    relay: ForgeWriterRelay

    def perform(self, asked: OwnerRequest, *, selected: OnBehalfApproval | None = None) -> httpx.Response:
        request = signed(asked, exact_review=selected is not None)
        target = canonical_on_behalf_target(f"{asked.project}!{asked.iid}", forge=asked.forge)
        order = spend(asked.account, target, asked.verb.order_action, selected=selected)
        try:
            return self.relay.owner_verb(request)
        except ForgeWriterNoAnswerError:
            raise
        except (ForgeWriterRefusedError, ForgeWriterUnavailableError):
            Consent.give_back(order)
            raise
