"""The one receiver of forge deliveries: every refusal is decided before anything is stored, then the one ingest path.

The order is fixed: the forge is served, the headers match, the body is JSON of a declared and bounded length, the
event is one the forge arm takes, the secret is readable, the proof holds over the raw body, the forge's allowance
is not spent, the body parses; only then the arm's own refusals and the ingest.
"""

import json
import logging
import re
from dataclasses import dataclass, field

from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from teatree.core.intake.forge_ingest_counting import count_ingest
from teatree.core.views._webhook_persistence import ingest_response
from teatree.types import RawAPIDict
from teatree.webhook_receiver.config import MAX_DELIVERY_BYTES
from teatree.webhook_receiver.delivery import Delivery, ForgeArm
from teatree.webhook_receiver.github_arm import GitHubArm
from teatree.webhook_receiver.gitlab_arm import GitLabArm
from teatree.webhook_receiver.rate_limit import webhook_rate_limiter
from teatree.webhook_receiver.secrets import WebhookSecretUnavailableError, webhook_secret

logger = logging.getLogger(__name__)

ARMS: dict[str, ForgeArm] = {arm.forge: arm for arm in (GitHubArm(), GitLabArm())}
_CONTENT_LENGTH = re.compile(r"[0-9]{1,20}")
_JSON = "application/json"
_NO_DELIVERY = Delivery("", "")


def _refused(forge: str, status: int) -> HttpResponse:
    count_ingest(f"{forge}:refused:{status}")
    return HttpResponse(status=status)


@dataclass
class _Reception:
    """One delivery as it is read; each step refuses with a status or lets the next one read further."""

    arm: ForgeArm
    request: HttpRequest
    delivery: Delivery = _NO_DELIVERY
    secret: str = ""
    payload: RawAPIDict = field(default_factory=dict)

    def answer(self) -> HttpResponse:
        steps = (self._headers, self._length, self._event, self._secret, self._proof, self._allowance, self._json)
        if (status := next((found for step in steps if (found := step()) is not None), None)) is not None:
            return _refused(self.arm.forge, status)
        if self.arm.answered_unstored(self.delivery):
            return HttpResponse(status=200)
        if (status := self.arm.refusal(self.delivery, self.payload)) is not None:
            return _refused(self.arm.forge, status)
        return ingest_response(self.arm.record(self.delivery, self.payload))

    def _headers(self) -> int | None:
        if (delivery := self.arm.delivery(self.request)) is None:
            return 400
        self.delivery = delivery
        return None if self.request.content_type == _JSON else 415

    def _length(self) -> int | None:
        declared = self.request.headers.get("Content-Length", "")
        if not declared:
            return 411
        if not _CONTENT_LENGTH.fullmatch(declared):
            return 400
        return 413 if int(declared) > MAX_DELIVERY_BYTES else None

    def _event(self) -> int | None:
        return None if self.arm.subscribes(self.delivery.event) else 400

    def _secret(self) -> int | None:
        try:
            self.secret = webhook_secret(self.arm.secret_row(self.delivery))
        except WebhookSecretUnavailableError as exc:
            logger.warning("%s delivery %s answered 503: %s", self.arm.forge, self.delivery.delivery, exc)
            return 503
        return None

    def _proof(self) -> int | None:
        body = self.request.body
        if len(body) != int(self.request.headers["Content-Length"]):
            return 400
        return None if self.arm.signed(self.request, body, self.secret) else 401

    def _allowance(self) -> int | None:
        return None if webhook_rate_limiter().allow(self.arm.forge) else 429

    def _json(self) -> int | None:
        try:
            payload = json.loads(self.request.body)
        except ValueError:
            return 400
        if not isinstance(payload, dict):
            return 400
        self.payload = payload
        return None


@csrf_exempt
@require_POST
def receive(request: HttpRequest, forge: str) -> HttpResponse:
    """A delivery of *forge*; a forge the instance does not serve is not found, so the receiver is off by default."""
    if forge not in getattr(settings, "WEBHOOK_FORGES", frozenset()):
        return HttpResponse(status=404)
    return _Reception(ARMS[forge], request).answer()
