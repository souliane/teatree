import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Final, NoReturn, Protocol
from urllib.parse import quote

import httpx
from django.core.exceptions import ImproperlyConfigured
from django.db import DatabaseError, transaction

from teatree.config.closed_projects import ProjectWriteRefusedError, declarations_refusal, refuse_write
from teatree.core.backend_protocols import BackendResolutionError
from teatree.core.intake.forge_payload import login_of, web_url_of
from teatree.core.issue_writes.issue_origin import unasked_refusal
from teatree.core.merge.armed_merge import ArmedMergeUnreadableError, release_armed_merge
from teatree.core.merge.bound_token import gated_merge, sends_the_gated_write
from teatree.core.merge.car_leave import car_being_left
from teatree.core.merge.train_scan import joined_by_the_factory
from teatree.core.self_forge_identities import (
    is_registered_issue_admin,
    issue_author_is_self,
    issue_author_login,
    self_identity_set,
)
from teatree.core.send_proxy import OutboundBlockedError
from teatree.core.session_identity import current_session_id
from teatree.forge_identity import Identity, TokenHandle, denied
from teatree.forge_identity.routing import worker_route
from teatree.forge_writer.policy import person_edit_refusal
from teatree.forge_writer.rules.rest import OWNER_KINDS
from teatree.forge_writer.rules.rest import refusal as rest_refusal
from teatree.forge_writer.transport import may_have_gone_out
from teatree.forge_writes import audit_link, log_line
from teatree.forge_writes.bot_authored_repos import bot_authored_slugs
from teatree.forge_writes.limits import WriteLimits
from teatree.forge_writes.person_lane import OwnLogin, PersonLane
from teatree.forge_writes.policy import (
    colleague_refusal,
    escape_text_fields,
    label_refusal,
    presence_exemption,
    unrouted_refusal,
)
from teatree.forge_writes.project_path import with_project_path
from teatree.forge_writes.request import UNIDENTIFIED, UNSAFE_PATH, WriteRequest, WrittenAs, classify
from teatree.forge_writes.routes import GITHUB, UPLOAD
from teatree.ops.models import ForgeWrite
from teatree.types import RawAPIDict
from teatree.utils.forge import forge_of_api, note_url
from teatree.utils.github_merge_queue import JOIN, LEAVE
from teatree.utils.gitlab_project_path import canonical_project_path
from teatree.utils.pr_ref import PrRef
from teatree.utils.repo_argument import DOT_SEGMENT_REFUSAL, train_car_endpoint
from teatree.utils.write_landing import write_landed

logger = logging.getLogger(__name__)

_REASON_LIMIT: Final = 500
PRESENCE_PURPOSE: Final = "presence"


class WriteClient(Protocol):
    base_url: str
    token: str

    def get_json(self, endpoint: str) -> object: ...

    def clear_response_cache(self) -> None: ...


class ForgeWriteRefusedError(OutboundBlockedError, httpx.HTTPError):
    """Both `httpx.HTTPError` and `OutboundBlockedError` callers already degrade on a failed or withheld write."""

    def __init__(self, reason: str) -> None:
        httpx.HTTPError.__init__(self, reason)


def run_id() -> str:
    return current_session_id() or f"pid-{os.getpid()}"


def _in_ledger[T](step: Callable[..., T], *args: object, **kwargs: object) -> T | None:
    try:
        with transaction.atomic():
            return step(*args, **kwargs)
    except DatabaseError:
        logger.warning("forge write ledger: %s failed", getattr(step, "__name__", "a step"), exc_info=True)
        return None


def _gated_queue_write(request: WriteRequest, payload: object) -> tuple[str, int, str] | None:
    """The pull request a queue write may move: the gated merge's for the join, the factory's own car for the leave."""
    joins = request.kind == "graphql_mutation" and isinstance(payload, dict) and payload.get("query") == JOIN
    if joins and (gated := gated_merge()) is not None:
        return gated
    leaves = request.kind == "graphql_mutation" and isinstance(payload, dict) and payload.get("query") == LEAVE
    own = car_being_left() if leaves else None
    return None if own is None or own.host_kind != GITHUB else (own.slug, own.pr_id, "")


@dataclass(slots=True)
class _Write:
    client: WriteClient
    request: WriteRequest
    payload: object
    purpose: str
    run: str = field(default_factory=run_id)
    limits: WriteLimits | None = None
    relayed: bool = False
    writer_refusal: str = ""
    identity: Identity | None = None
    own_login: str = ""

    def execute(self, send: Callable[[object], httpx.Response]) -> httpx.Response:
        try:
            limits = WriteLimits.current()
        except (ImproperlyConfigured, ValueError, TypeError) as exc:
            self._refuse(f"the write limits cannot be read ({type(exc).__name__})")
        self.limits = limits
        if reason := declarations_refusal():
            self._refuse(reason)
        self._vet(limits)
        self._vet_cancel()
        self._release_an_armed_merge()
        row = self._reserve(limits)
        try:
            response = send(self.payload)
        except Exception as exc:
            _in_ledger(
                row.unanswered if may_have_gone_out(exc) else row.failed, f"{type(exc).__name__}: {exc}"[:_REASON_LIMIT]
            )
            raise
        if not write_landed(response.status_code):
            _in_ledger(row.failed, f"HTTP {response.status_code}")
            self._denied(response.status_code)
            return response
        self._landed(row, response, limits)
        return response

    @property
    def _written_as(self) -> WrittenAs:
        return UNIDENTIFIED if self.identity is None else self.identity.written_as

    def _denied(self, status: int) -> None:
        wrong_item = self.request.item_iid is not None and status == httpx.codes.NOT_FOUND
        if self.identity is not None and not wrong_item:
            denied(self.identity, status)

    def _refuse(self, reason: str, row: ForgeWrite | None = None) -> NoReturn:
        logger.warning("forge write refused: %s %s: %s", self.request.method, self.request.endpoint, reason)
        refused = row or _in_ledger(
            ForgeWrite.objects.record_refusal,
            self.request,
            run_id=self.run,
            reason=reason,
            identity=self._written_as,
        )
        if refused is not None and self.limits is not None:
            log_line.announce(refused, self.limits)
        raise ForgeWriteRefusedError(reason)

    def _vet(self, limits: WriteLimits) -> None:
        if self.request.kind == UNSAFE_PATH:
            self._refuse(DOT_SEGMENT_REFUSAL)
        owner_write = self._gated_owner_write()
        queue_write = self._moves_the_gated_queue_entry()
        if (reason := unrouted_refusal(self.request, self.payload)) and not (
            queue_write or (self.request.kind in OWNER_KINDS and owner_write)
        ):
            self._refuse(reason)
        if not queue_write and (
            reason := rest_refusal(
                self.request.project_path or self.request.project_ref,
                self.request.kind,
                forge=self.request.forge,
                owner_write=owner_write,
                item_kind=self.request.item_kind,
            )
        ):
            self._refuse(self.writer_refusal if not self.request.project_path and self.writer_refusal else reason)
        self._check_project()
        if reason := unasked_refusal(self.request.kind):
            self._refuse(reason)
        if reason := label_refusal(self.request, self.payload, limits.label_allowlist, api_url=self.client.base_url):
            self._refuse(reason)
        if self.writer_refusal:
            self._refuse(self.writer_refusal)
        if (
            self.request.edits_item
            and self.request.kind != "graphql_mutation"
            and not (self.relayed and self.request.kind == "mr_edit")
        ):
            self._vet_item()
        if self.request.comment_author:
            self._vet_comment()

    def _check_project(self) -> None:
        github_mutation = self.request.forge == GITHUB and self.request.kind == "graphql_mutation"
        if github_mutation or (self.request.forge != GITHUB and self.request.method != "GRAPHQL"):
            try:
                refuse_write(
                    self.request.project_path,
                    issue=self.request.item_iid if self.request.item_kind == "issue" else None,
                )
            except ProjectWriteRefusedError as exc:
                reason = self.writer_refusal if not self.request.project_path else ""
                self._refuse(reason or str(exc))

    def _vet_cancel(self) -> None:
        if self.request.kind != "auto_merge_cancel":
            return
        path = self.request.project_path or self._path_of(self.request.project_id)
        iid = self.request.item_iid or 0
        try:
            car = self.client.get_json(train_car_endpoint(f"projects/{quote(path, safe='')}", iid))
        except (httpx.HTTPError, BackendResolutionError, ValueError):
            car = None
        # The forge's cancel names the merge request only, so the live car is checked against the factory's own join.
        if not joined_by_the_factory(PrRef(path, iid, "gitlab"), car):
            self._refuse("the factory cancels only the merge train car it joined itself, never a merge a person armed")

    def _moves_the_gated_queue_entry(self) -> bool:
        """Whether this joins the gated pull request at its head, or takes the factory's own car off the queue."""
        if (gated := _gated_queue_write(self.request, self.payload)) is None:
            return False
        project, pr_id, head = gated
        variables = self.payload.get("variables") if isinstance(self.payload, dict) else None
        if not isinstance(variables, dict) or variables.get("expectedHeadOid", "") != head:
            return False
        try:
            pull = self.client.get_json(f"repos/{project}/pulls/{pr_id}")
        except (httpx.HTTPError, BackendResolutionError):
            return False
        node = pull.get("node_id") if isinstance(pull, dict) else None
        return bool(node) and node == variables.get("pullRequestId")

    def _gated_owner_write(self) -> bool:
        sha = self.payload.get("sha") if isinstance(self.payload, dict) else None
        return sends_the_gated_write(
            self.request.kind, canonical_project_path(self.request.project_path), self.request.item_iid, sha
        )

    def _release_an_armed_merge(self) -> None:
        """While the e2e gate holds a merge that stays armed, a thread resolve is refused."""
        if (iid := self._resolves_discussions_of()) is None or self.request.forge == GITHUB:
            return
        path = self.request.project_path or self._path_of(self.request.project_id)
        url = f"{self.client.base_url.removesuffix('/api/v4')}/{path}/-/merge_requests/{iid}"
        try:
            held = release_armed_merge(url)
        except ArmedMergeUnreadableError as exc:
            self._refuse(str(exc)[:_REASON_LIMIT])
        if held:
            self._refuse(f"the e2e gate holds the armed merge, so the factory does not resolve: {held}"[:_REASON_LIMIT])

    def _resolves_discussions_of(self) -> int | None:
        payload = self.payload if isinstance(self.payload, dict) else {}
        if self.request.kind == "resolve" and payload.get("resolved") is True:
            return self.request.item_iid
        resolving = payload.get("merge_request_to_resolve_discussions_of")
        return int(resolving) if self.request.kind == "issue_create" and str(resolving or "").isdigit() else None

    def _vet_comment(self) -> None:
        try:
            comment = self.client.get_json(self.request.endpoint)
        except (httpx.HTTPError, BackendResolutionError) as exc:
            self._refuse(f"the comment could not be read ({type(exc).__name__}), so its author is unknown")
        if not isinstance(comment, dict):
            self._refuse("the comment did not come back as a comment, so its author is unknown")
        author = issue_author_login(comment)
        identities = self_identity_set(web_url_of(comment) or self.client.base_url)
        if not issue_author_is_self(author, identities):
            identities = {*identities, self._writer_login()}
        if reason := colleague_refusal(self.request, author=author, identities=identities, exempt=False):
            self._refuse(reason)

    def _vet_item(self) -> None:
        item = self._read_item()
        author = issue_author_login(item)
        exempt = self.purpose == PRESENCE_PURPOSE and presence_exemption(
            self.request, self.payload, factory_slugs=bot_authored_slugs(forge=self.request.forge)
        )
        url = web_url_of(item) or self.client.base_url
        identities = self_identity_set(url)
        if not (exempt or issue_author_is_self(author, identities)):
            login = author if self.request.item_kind == "issue" and is_registered_issue_admin(author, url) else ""
            identities = {*identities, login or self._writer_login()}
        if reason := colleague_refusal(self.request, author=author, identities=identities, exempt=exempt):
            self._refuse(reason)
        if self.own_login and self.request.kind == "mr_edit":
            project = self.request.project_path or self._path_of(self.request.project_id)
            if reason := person_edit_refusal(project, self.payload, item):
                self._refuse(reason)

    def _writer_login(self) -> str:
        if self.own_login:
            return self.own_login
        try:
            user = self.client.get_json("user")
        except (httpx.HTTPError, BackendResolutionError):
            return ""
        return login_of(user).casefold()

    def _read_item(self) -> RawAPIDict:
        try:
            item = self.client.get_json(self.request.item_endpoint)
        except (httpx.HTTPError, BackendResolutionError) as exc:
            self._refuse(f"{self.request.item_path} could not be read ({type(exc).__name__}), so its author is unknown")
        if not isinstance(item, dict):
            self._refuse(f"{self.request.item_path} did not come back as an item, so its author is unknown")
        return item

    def _reserve(self, limits: WriteLimits) -> ForgeWrite:
        try:
            row = ForgeWrite.objects.reserve(
                self.request,
                run_id=self.run,
                per_item_per_hour=limits.per_item_per_hour,
                per_day=limits.per_day,
                identity=self._written_as,
            )
        except DatabaseError as exc:
            self._refuse(f"the write ledger cannot count ({type(exc).__name__}), so the cap cannot be checked")
        if row.status == ForgeWrite.Status.REFUSED:
            self._refuse(row.reason, row)
        return row

    def _landed(self, row: ForgeWrite, response: httpx.Response, limits: WriteLimits) -> None:
        body = _object_of(response)
        project_id = body.get("project_id")
        project_id = project_id if isinstance(project_id, int) else self.request.project_id
        path = self.request.project_path or self._path_of(project_id)
        _in_ledger(row.landed, project_id=project_id, project_path=path, url=self._url(body, path))
        if audit_pk := audit_link.claim(f"{self.request.forge}:{path}"):
            _in_ledger(ForgeWrite.objects.filter(pk=row.pk).update, send_audit_id=audit_pk)
        if self.relayed:
            _in_ledger(ForgeWrite.objects.claim_log, row)
        else:
            log_line.announce(row, limits)

    def _path_of(self, project_id: int | None) -> str:
        if project_id is None:
            return ""
        unresolved = replace(self.request, project_id=project_id, project_path="")
        return with_project_path(unresolved, self.client)[0].project_path

    def _url(self, body: RawAPIDict, path: str) -> str:
        if self.request.forge == GITHUB:
            return web_url_of(body)
        host = self.client.base_url.removesuffix("/api/v4")
        segment = "merge_requests" if self.request.item_kind == "mr" else "issues"
        item_url = f"{host}/{path}/-/{segment}/{self.request.item_iid}" if path and self.request.item_iid else ""
        if item_url and (note_id := _note_id(self.request.kind, body)):
            return note_url(item_url, note_id)
        return str(body.get("web_url") or item_url)


def _object_of(response: httpx.Response) -> RawAPIDict:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _note_id(kind: str, body: RawAPIDict) -> object:
    if kind == "note":
        return body.get("id")
    notes = body.get("notes")
    if kind == "discussion" and isinstance(notes, list) and notes and isinstance(notes[0], dict):
        return notes[0].get("id")
    return None


class _Relay(Protocol):
    def send(self, method: str, endpoint: str, payload: object = None) -> httpx.Response: ...

    def upload_file(self, project: str, source: Path) -> httpx.Response: ...


def _relayed(relay: _Relay, request: WriteRequest, method: str, endpoint: str) -> Callable[[object], httpx.Response]:
    if request.kind == UPLOAD:
        return lambda source: relay.upload_file(request.project_ref, Path(str(source)))
    return lambda body: relay.send(method, endpoint, body)


@dataclass(frozen=True, slots=True)
class ForgeWriteGuard:
    client: WriteClient
    purpose: str = ""
    bound_to: TokenHandle | None = None

    def write(
        self, method: str, endpoint: str, payload: object, send: Callable[[object], httpx.Response]
    ) -> httpx.Response:
        request, unresolved = with_project_path(
            classify(method, endpoint, forge=forge_of_api(self.client.base_url)), self.client, payload=payload
        )
        # A queue write names a pull request node and no repository; the vetting admits it for its one request alone.
        if gated := _gated_queue_write(request, payload):
            request, unresolved = replace(request, project_path=gated[0]), ""
        route = worker_route(self.client.base_url, request)
        relay = route.relay
        sender = send if relay is None else _relayed(relay, request, method, endpoint)
        refusal = unresolved or route.refusal
        own = OwnLogin.of(route.identity)
        if lane := PersonLane.of(route.identity, request):
            payload, sender = lane.carried(payload), lane.refusals_as_requests(sender)
        elif own is not None:
            sender, unfit = own.carried_by(sender, self.bound_to)
            refusal = refusal or unfit
        write = _Write(
            self.client,
            request,
            escape_text_fields(payload),
            self.purpose,
            relayed=relay is not None,
            writer_refusal=refusal,
            identity=route.identity,
            own_login=own.login if own else "",
        )
        try:
            return write.execute(sender)
        finally:
            self.client.clear_response_cache()
