"""GitLab's arm of the receiver: a project hook's delivery, signed with the hook's signing key, id and time included."""

import re
import time
from collections.abc import Callable

from django.http import HttpRequest

from teatree.backends.gitlab.event_vocabulary import SUBSCRIBED
from teatree.core.models import IncomingEvent
from teatree.core.views._gitlab_record import gitlab_ingestion_record
from teatree.core.views._webhook_persistence import IngestionRecord
from teatree.secret_store.secret_label import SecretLabel
from teatree.secret_store.secret_registry import GITLAB_HOOK_WEBHOOK
from teatree.types import RawAPIDict
from teatree.webhook_receiver.delivery import Delivery
from teatree.webhook_receiver.signature import GitLabSigned, gitlab_signed

_DELIVERY = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_EVENT = re.compile(r"[A-Za-z ]{1,64}")


def _family(event_header: str) -> str:
    return event_header.removesuffix(" Hook").lower().replace(" ", "_")


class GitLabArm:
    forge = IncomingEvent.Source.GITLAB

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock

    @staticmethod
    def delivery(request: HttpRequest) -> Delivery | None:
        delivery = request.headers.get("webhook-id", "")
        event = request.headers.get("X-Gitlab-Event", "")
        return Delivery(delivery, event) if _DELIVERY.fullmatch(delivery) and _EVENT.fullmatch(event) else None

    @staticmethod
    def subscribes(event: str) -> bool:
        return _family(event) in SUBSCRIBED

    @staticmethod
    def secret_row(delivery: Delivery) -> SecretLabel:
        del delivery
        return GITLAB_HOOK_WEBHOOK

    def signed(self, request: HttpRequest, body: bytes, secret: str) -> bool:
        headers = request.headers
        claim = GitLabSigned(
            headers.get("webhook-id", ""),
            headers.get("webhook-timestamp", ""),
            body,
            headers.get("webhook-signature", ""),
        )
        return gitlab_signed(secret, claim, now=self._clock())

    @staticmethod
    def answered_unstored(delivery: Delivery) -> bool:
        del delivery
        return False

    @staticmethod
    def refusal(delivery: Delivery, payload: RawAPIDict) -> int | None:
        del delivery, payload
        return None

    @staticmethod
    def record(delivery: Delivery, payload: RawAPIDict) -> IngestionRecord:
        return gitlab_ingestion_record(
            payload,
            delivery_id=delivery.delivery,
            event_header=delivery.event,
            origin=IncomingEvent.Origin.WEBHOOK,
            occurred_at=None,
        )
