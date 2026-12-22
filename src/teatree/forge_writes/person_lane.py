import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass

import httpx

from teatree.forge_identity import Action, Identity, Kind, TokenHandle, grants
from teatree.forge_writer.policy import USER_CREATE_FIELDS, USER_EDIT_FIELDS
from teatree.forge_writer.relay import ForgeWriterRefusedError
from teatree.forge_writer.user_fallback import USER_LANE_REMEDY
from teatree.forge_writes.request import WriteRequest
from teatree.utils.write_credential import SigningSend, sent_as

logger = logging.getLogger(__name__)

type Send = Callable[[object], httpx.Response]


@dataclass(frozen=True, slots=True)
class PersonLane:
    """A merge request write the writer makes under a person's own token: what it carries, and what its refusal asks."""

    request: WriteRequest

    @classmethod
    def of(cls, identity: Identity | None, request: WriteRequest) -> "PersonLane | None":
        return cls(request) if identity is not None and identity.via == "writer" else None

    def carried(self, payload: object) -> object:
        if not isinstance(payload, Mapping):
            return payload
        fields = USER_CREATE_FIELDS if self.request.kind == "mr_create" else USER_EDIT_FIELDS
        if left_out := sorted(set(payload) - fields):
            logger.warning(
                "the writer's person lane carries no %s: left out of the merge request on %s",
                ", ".join(left_out),
                self.request.project_path,
            )
        return {name: value for name, value in payload.items() if name in fields}

    def refusals_as_requests(self, send: Send) -> Send:
        def sender(body: object) -> httpx.Response:
            try:
                return send(body)
            except ForgeWriterRefusedError as refused:
                if self.request.kind != "mr_create" or refused.status != httpx.codes.FORBIDDEN:
                    raise
                project = self.request.project_path
                missing = f"the forge writer's person lane refused it ({refused})"
                request = grants.requested(Action.MR_WRITE, project, missing, remedy=USER_LANE_REMEDY)
                raise ForgeWriterRefusedError(str(request)) from refused

        return sender


@dataclass(frozen=True, slots=True)
class OwnLogin:
    """A merge request write the instance sends itself, under the person's own login the ladder chose for it."""

    identity: Identity
    credential: TokenHandle

    @classmethod
    def of(cls, identity: Identity | None) -> "OwnLogin | None":
        if identity is None or identity.kind is not Kind.USER_FALLBACK or identity.via != "direct":
            return None
        return None if identity.token is None else cls(identity, identity.token)

    @property
    def login(self) -> str:
        return self.identity.account.casefold()

    def carried_by(self, send: Send, bound: TokenHandle | None) -> tuple[Send, str]:
        """*send* under the chosen login, or why it cannot carry this write."""
        if isinstance(send, SigningSend):
            return self._signed(send), ""
        if bound is None:
            return send, (
                f"this sender does not say which login it sends under, so it cannot be held to "
                f"{self.identity.account}'s own login ({self.credential!r}) that was chosen for this write"
            )
        if bound.fingerprint == self.credential.fingerprint:
            return send, ""
        return send, (
            f"this write can go out only under {bound!r}, not under {self.identity.account}'s own login "
            f"({self.credential!r}) that was chosen for it"
        )

    def _signed(self, send: Send) -> Send:
        def sender(body: object) -> httpx.Response:
            with sent_as(self.credential.value()):
                return send(body)

        return sender
