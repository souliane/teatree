"""The writer's two routes. They coordinate: admit, find the token, run the guard, send, answer."""

import json
import sqlite3
from collections.abc import Callable
from dataclasses import asdict, replace
from functools import cache
from urllib.parse import quote

import httpx
from django.core.exceptions import RequestDataTooBig
from django.http import HttpRequest, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from teatree.config.closed_projects import ProjectWriteRefusedError, declarations_refusal, refuse_write
from teatree.forge_writer.github_app_tokens import APP_PULL_REQUEST_TOKENS, AppPullRequestTokens
from teatree.forge_writer.github_owner import GitHubPersonStore
from teatree.forge_writer.guard import GuardedWrite, UnrecordedAttributionError, WriteCapError, WriteGuard, write_guard
from teatree.forge_writer.hand_merge_record import HandMergeRecords
from teatree.forge_writer.ledger import RUN_ID_LIMIT, Caller
from teatree.forge_writer.limits import WriteLimitsError
from teatree.forge_writer.owner_pool_source import OwnerPoolSource, owner_pool_store
from teatree.forge_writer.owner_request import MalformedOwnerRequestError, MergeRecordRequest, OwnerRequest, Verb
from teatree.forge_writer.owner_verbs import ActInterruptedError, OwnerRefusedError, OwnerVerbs
from teatree.forge_writer.policy import (
    UPLOAD_KIND,
    Admitted,
    PolicyRefusalError,
    RuleRefusalError,
    admit,
    app_payload,
    user_payload,
)
from teatree.forge_writer.receipt_seal import ReceiptCheck
from teatree.forge_writer.request_reading import (
    MalformedRequestError,
    answer_body,
    owner_body,
    request_fields,
    stated_head,
)
from teatree.forge_writer.rules.rest import refusal as rest_refusal
from teatree.forge_writer.tokens import BotTokenStore
from teatree.forge_writer.transport import NoWriteTokenError, PinnedSender
from teatree.forge_writer.upload import MediaUpload, RefusedUploadError
from teatree.forge_writer.user_fallback import UserFallbackStore, person_store
from teatree.forge_writer.venue import pinned_api
from teatree.utils.forge import GITHUB_API_URL
from teatree.utils.forge_write_routes import with_project_ref

BAD_REQUEST = 400
REFUSED = 403
CAP_REACHED = 429
GUARD_UNREADY = 503
GITLAB_UNREACHABLE = 502
_LOG_PAGE_LIMIT = 500


@cache
def bot_tokens() -> BotTokenStore:
    return BotTokenStore()


@cache
def user_tokens() -> UserFallbackStore:
    return UserFallbackStore()


@cache
def owner_pool() -> UserFallbackStore:
    return owner_pool_store(OwnerPoolSource.for_venue())


def _refused(reason: str, status: int = REFUSED) -> JsonResponse:
    return JsonResponse({"refused": reason}, status=status)


#: The lanes whose payload is held to the fields that lane may write.
_LANE_PAYLOADS: dict[str, Callable[[Admitted, object], object]] = {"user": user_payload, "app": app_payload}


def _sender_for(lane: str) -> tuple[BotTokenStore | UserFallbackStore | AppPullRequestTokens, PinnedSender]:
    """The token source of a lane and the sender that writes with it: the App's goes to GitHub, the others to GitLab."""
    if lane == "app":
        return APP_PULL_REQUEST_TOKENS, PinnedSender(GITHUB_API_URL, APP_PULL_REQUEST_TOKENS, "github")
    tokens = user_tokens() if lane == "user" else bot_tokens()
    return tokens, PinnedSender(pinned_api(), tokens)


def _check_project(project: str, *, item: str, kind: str, caller: Caller) -> None:
    collection, _, number = item.partition("/")
    try:
        refuse_write(project, issue=int(number) if collection == "issues" and number.isdecimal() else None)
    except ProjectWriteRefusedError as exc:
        write_guard().refused(project=project, item=item, kind=kind, caller=caller, reason=str(exc))
        raise RuleRefusalError(str(exc)) from exc


def _admit_write(method: str, endpoint: str, payload: object, caller: Caller, guard: WriteGuard) -> Admitted:
    try:
        admitted = admit(method, endpoint, allow_user=True, allow_app=True)
        if (checked := _LANE_PAYLOADS.get(admitted.lane)) is not None:
            try:
                checked(admitted, payload)
            except ValueError as exc:
                raise PolicyRefusalError(method, endpoint) from exc
    except PolicyRefusalError as exc:
        guard.refused(project="", item="", kind="other", caller=caller, reason=str(exc))
        raise
    if admitted.kind == UPLOAD_KIND:
        refusal = PolicyRefusalError(method, endpoint)
        guard.refused(project="", item="", kind="other", caller=caller, reason=str(refusal))
        raise refusal
    return admitted


def _written(request: HttpRequest) -> JsonResponse:
    method, endpoint, payload, caller = request_fields(request)
    guard = write_guard()
    admitted = _admit_write(method, endpoint, payload, caller, guard)
    caller = replace(caller, head_sha=stated_head(admitted.kind, payload))
    tokens, sender = _sender_for(admitted.lane)
    try:
        app = tokens.destination(admitted.project_ref) if isinstance(tokens, AppPullRequestTokens) else None
        token = app.token if app is not None else sender.require_token(admitted)
        ruled_project = app.path if app is not None else sender.project_path(admitted, token=token)
        _check_project(ruled_project, item=admitted.item, kind=admitted.kind, caller=caller)
        if reason := rest_refusal(ruled_project, admitted.kind, forge=admitted.forge):
            guard.refused(project=ruled_project, item=admitted.item, kind=admitted.kind, caller=caller, reason=reason)
            raise RuleRefusalError(reason)
        admitted = replace(admitted, project_ref=app.path if app is not None else _gitlab_ref(admitted, ruled_project))
        endpoint = with_project_ref(endpoint, admitted.project_ref, forge=sender.forge)
        if isinstance(tokens, AppPullRequestTokens):
            payload = tokens.prepare(admitted, method, payload, destination=app)
        elif isinstance(tokens, UserFallbackStore):
            payload = tokens.prepare(admitted, method, payload)
        identity = tokens.label()
    except NoWriteTokenError as exc:
        project = (tokens if admitted.lane == "app" else bot_tokens()).path_for(
            admitted.project_ref
        ) or admitted.project_ref
        guard.refused(project=project, item=admitted.item, kind=admitted.kind, caller=caller, reason=str(exc))
        raise
    guarded = GuardedWrite(admitted, ruled_project, payload, caller, identity=identity)
    response = guard.write(guarded, lambda body: sender.send(admitted, method, endpoint, body, token=token))
    return JsonResponse({"status": response.status_code, "body": answer_body(response)})


def _gitlab_ref(admitted: Admitted, project: str) -> str:
    return admitted.project_ref if admitted.project_ref.isdecimal() else quote(project, safe="")


def _uploaded(request: HttpRequest) -> JsonResponse:
    try:
        body = json.loads(request.body)
    except (ValueError, RequestDataTooBig) as exc:
        msg = "the request is not JSON within the size an upload may take"
        raise MalformedRequestError(msg) from exc
    if not isinstance(body, dict):
        msg = "the request is a JSON object"
        raise MalformedRequestError(msg)
    run_id = body.get("run")
    caller = Caller((run_id if isinstance(run_id, str) else "")[:RUN_ID_LIMIT])
    guard = write_guard()
    try:
        media = MediaUpload.parse(body)
        admitted = admit("POST", f"projects/{media.project}/uploads")
    except (RefusedUploadError, PolicyRefusalError) as exc:
        guard.refused(project="", item="uploads", kind=UPLOAD_KIND, caller=caller, reason=str(exc))
        raise
    caller = replace(caller, stated_reason=f"{media.file_name} {len(media.content)} bytes")
    tokens = bot_tokens()
    sender = PinnedSender(pinned_api(), tokens)
    admitted = replace(admitted, item=f"uploads/{caller.run_id}")
    try:
        token = sender.require_token(admitted)
    except NoWriteTokenError as exc:
        guard.refused(project=media.project, item=admitted.item, kind=admitted.kind, caller=caller, reason=str(exc))
        raise
    project = sender.project_path(admitted, token=token)
    _check_project(project, item=admitted.item, kind=admitted.kind, caller=caller)
    if reason := rest_refusal(project, admitted.kind):
        guard.refused(project=project, item=admitted.item, kind=admitted.kind, caller=caller, reason=reason)
        raise RuleRefusalError(reason)
    named = {"file_name": media.file_name, "size": len(media.content)}
    admitted = replace(admitted, project_ref=_gitlab_ref(admitted, project))
    guarded = GuardedWrite(admitted, project, named, caller, identity=tokens.label())
    response = guard.write(guarded, lambda _named: sender.upload(admitted, media, token=token))
    return JsonResponse({"status": response.status_code, "body": answer_body(response)})


def _problem_of(exc: Exception) -> str:
    if isinstance(exc, (WriteLimitsError, UnrecordedAttributionError)):
        return str(exc)
    return f"the writer's record cannot be used ({type(exc).__name__})"


def _refuse_while_the_declarations_cannot_be_read() -> None:
    if reason := declarations_refusal():
        write_guard().refused(project="", item="", kind="other", caller=Caller(""), reason=reason)
        raise RuleRefusalError(reason)


def _answering(handle: Callable[[], JsonResponse]) -> JsonResponse:
    try:
        _refuse_while_the_declarations_cannot_be_read()
        return handle()
    except (MalformedRequestError, MalformedOwnerRequestError) as exc:
        return _refused(str(exc), BAD_REQUEST)
    except (PolicyRefusalError, RuleRefusalError, NoWriteTokenError, OwnerRefusedError, RefusedUploadError) as exc:
        return _refused(str(exc))
    except WriteCapError as exc:
        return _refused(str(exc), CAP_REACHED)
    except (WriteLimitsError, UnrecordedAttributionError, sqlite3.Error, OSError) as exc:
        return _refused(_problem_of(exc), GUARD_UNREADY)
    except httpx.TransportError as exc:
        return JsonResponse({"error": f"GitLab could not be reached ({type(exc).__name__})"}, status=GITLAB_UNREACHABLE)


def _identity_of(account: str) -> tuple[UserFallbackStore, bool]:
    pool = owner_pool()
    try:
        if pool.grant().handle == account.casefold():
            return pool, False
    except NoWriteTokenError:
        pass
    return person_store(account), True


def _owner_verb(request: HttpRequest, verb: Verb) -> JsonResponse:
    asked = OwnerRequest.parse(verb, owner_body(request))
    _check_project(asked.project, item=str(asked.iid), kind=verb.value, caller=asked.caller)
    if asked.forge == "github":
        # GitHub keeps no owner pool: the person's own token, and their recorded order for every act.
        store, own_order_only, api = GitHubPersonStore(asked.account), True, GITHUB_API_URL
    else:
        (store, own_order_only), api = _identity_of(asked.account), pinned_api()
    verbs = OwnerVerbs(store, write_guard(), api, ReceiptCheck.at_current_time(), own_order_only)
    try:
        response = verbs.perform(asked)
    except ActInterruptedError as exc:
        return JsonResponse({"error": str(exc)}, status=httpx.codes.GATEWAY_TIMEOUT)
    return JsonResponse({"status": response.status_code, "body": answer_body(response)})


def _merge_recorded(request: HttpRequest) -> JsonResponse:
    records = HandMergeRecords(owner_pool(), write_guard(), pinned_api())
    return JsonResponse({"recorded": records.record(MergeRecordRequest.parse(owner_body(request)))})


@csrf_exempt
@require_POST
def write(request: HttpRequest) -> JsonResponse:
    return _answering(lambda: _written(request))


@csrf_exempt
@require_POST
def upload(request: HttpRequest) -> JsonResponse:
    return _answering(lambda: _uploaded(request))


@csrf_exempt
@require_POST
def owner_verb(request: HttpRequest, verb: Verb) -> JsonResponse:
    return _answering(lambda: _owner_verb(request, verb))


@csrf_exempt
@require_POST
def merge_record(request: HttpRequest) -> JsonResponse:
    return _answering(lambda: _merge_recorded(request))


def _guard_state() -> tuple[str, str, dict[str, int]]:
    try:
        guard = write_guard()
        return "", guard.log_problem(), asdict(guard.limits)
    except (WriteLimitsError, sqlite3.Error, OSError) as exc:
        return _problem_of(exc), "", {}


@require_GET
def health(_request: HttpRequest) -> JsonResponse:
    guard, log, limits = _guard_state()
    return JsonResponse(
        {
            **bot_tokens().health(),
            "guard": guard,
            "log": log,
            "limits": limits,
            "user_fallback": user_tokens().health(),
            "owner_pool": owner_pool().health(),
        }
    )


@require_GET
def log(request: HttpRequest) -> JsonResponse:
    try:
        limit = min(int(request.GET.get("limit", "100")), _LOG_PAGE_LIMIT)
    except ValueError:
        return _refused("limit is a whole number", BAD_REQUEST)
    try:
        entries = write_guard().latest(limit)
    except (WriteLimitsError, sqlite3.Error, OSError) as exc:
        return _refused(_problem_of(exc), GUARD_UNREADY)
    return JsonResponse({"entries": [entry.as_dict() for entry in entries]})
