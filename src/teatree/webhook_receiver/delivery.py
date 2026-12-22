"""What one forge's arm of the receiver answers: its headers, its secret, its proof, its own refusals, its record."""

from dataclasses import dataclass
from typing import Protocol

from django.http import HttpRequest

from teatree.core.views._webhook_persistence import IngestionRecord
from teatree.secret_store.secret_label import SecretLabel
from teatree.types import RawAPIDict


@dataclass(frozen=True, slots=True)
class Delivery:
    """The delivery as its headers name it, each already matched against its pattern; *target* is GitHub's hook."""

    delivery: str
    event: str
    target: str = ""


class ForgeArm(Protocol):
    forge: str

    def delivery(self, request: HttpRequest) -> Delivery | None: ...

    def subscribes(self, event: str) -> bool: ...

    def secret_row(self, delivery: Delivery) -> SecretLabel: ...

    def signed(self, request: HttpRequest, body: bytes, secret: str) -> bool: ...

    def answered_unstored(self, delivery: Delivery) -> bool: ...

    def refusal(self, delivery: Delivery, payload: RawAPIDict) -> int | None: ...

    def record(self, delivery: Delivery, payload: RawAPIDict) -> IngestionRecord: ...
