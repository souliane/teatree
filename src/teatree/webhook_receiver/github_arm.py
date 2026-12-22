"""GitHub's arm of the receiver: a delivery names its hook, is signed with that hook's secret and speaks of that hook.

The App's deliveries and the repository or organization hooks' deliveries are signed with two secrets, so a body
signed for one is refused when its headers name the other. After the signature, a hook's delivery must name the
repository or organization the hook is on, and an App's delivery must pass the installation ledger's admission.
"""

import re

from django.http import HttpRequest

from teatree.core.intake.github_events import APP_EVENTS, PING
from teatree.core.models import GitHubAppInstallation, IncomingEvent
from teatree.core.views._github_record import github_ingestion_record, object_id, part, repo_key
from teatree.core.views._webhook_persistence import IngestionRecord
from teatree.secret_store.secret_label import SecretLabel
from teatree.secret_store.secret_registry import GITHUB_APP_WEBHOOK, GITHUB_HOOK_WEBHOOK
from teatree.types import RawAPIDict
from teatree.webhook_receiver.delivery import Delivery
from teatree.webhook_receiver.signature import github_signed

_DELIVERY = re.compile(r"[A-Za-z0-9-]{1,64}")
_EVENT = re.compile(r"[a-z_]{1,64}")
_TARGET_ID = re.compile(r"[1-9][0-9]{0,18}")
APP = "integration"
#: Each kind of hook a delivery may come from, and the secret it is signed with.
_SECRETS: dict[str, SecretLabel] = {
    APP: GITHUB_APP_WEBHOOK,
    "repository": GITHUB_HOOK_WEBHOOK,
    "organization": GITHUB_HOOK_WEBHOOK,
}


class GitHubArm:
    forge = IncomingEvent.Source.GITHUB

    @staticmethod
    def delivery(request: HttpRequest) -> Delivery | None:
        delivery = request.headers.get("X-GitHub-Delivery", "")
        event = request.headers.get("X-GitHub-Event", "")
        kind = request.headers.get("X-GitHub-Hook-Installation-Target-Type", "")
        target_id = request.headers.get("X-GitHub-Hook-Installation-Target-ID", "")
        if not (_DELIVERY.fullmatch(delivery) and _EVENT.fullmatch(event) and _TARGET_ID.fullmatch(target_id)):
            return None
        return Delivery(delivery, event, f"{kind}-{target_id}") if kind in _SECRETS else None

    @staticmethod
    def subscribes(event: str) -> bool:
        return event in APP_EVENTS or event == PING

    @staticmethod
    def secret_row(delivery: Delivery) -> SecretLabel:
        return _SECRETS[delivery.target.partition("-")[0]]

    @staticmethod
    def signed(request: HttpRequest, body: bytes, secret: str) -> bool:
        return github_signed(secret, body, request.headers.get("X-Hub-Signature-256", ""))

    @staticmethod
    def answered_unstored(delivery: Delivery) -> bool:
        return delivery.event == PING

    @staticmethod
    def refusal(delivery: Delivery, payload: RawAPIDict) -> int | None:
        kind, _, target_id = delivery.target.partition("-")
        if kind != APP:
            return None if object_id(part(payload, kind), "id") == int(target_id) else 403
        admitted = GitHubAppInstallation.objects.admits_payload(
            source=IncomingEvent.Source.GITHUB,
            signer=delivery.target,
            event=delivery.event,
            repo_key=repo_key(payload),
            payload=payload,
        )
        return None if admitted else 403

    @staticmethod
    def record(delivery: Delivery, payload: RawAPIDict) -> IngestionRecord:
        return github_ingestion_record(
            event=delivery.event,
            payload=payload,
            delivery=delivery.delivery,
            signer=delivery.target,
            origin=IncomingEvent.Origin.WEBHOOK,
        )
