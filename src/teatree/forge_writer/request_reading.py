"""What the writer reads off a call: a write request's fields and head, an owner request's body, an answer's body."""

import json
import re

import httpx
from django.http import HttpRequest

from teatree.forge_writer.ledger import COMMIT_ID, RUN_ID_LIMIT, Caller
from teatree.forge_writer.owner_request import MalformedOwnerRequestError

_STATED_REASON_LIMIT = 500
_ORIGIN = re.compile(r"writer|mcp|hook:[A-Za-z0-9_.-]{1,60}")
_SHA_KINDS = frozenset({"approve", "merge"})


class MalformedRequestError(ValueError):
    pass


def request_fields(request: HttpRequest) -> tuple[str, str, object, Caller]:
    try:
        body = json.loads(request.body)
        method, endpoint, payload = body["method"], body["endpoint"], body.get("payload")
        run_id = body.get("run") or ""
        stated_reason = body.get("stated_reason") or None
        origin = body.get("origin") or "writer"
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        msg = "the request is not a JSON object with a method and an endpoint"
        raise MalformedRequestError(msg) from exc
    texts = (method, endpoint, run_id, origin, stated_reason or "")
    if not all(isinstance(text, str) for text in texts):
        msg = "the method, the endpoint, the run, the origin and the stated reason are strings"
        raise MalformedRequestError(msg)
    if payload is not None and not isinstance(payload, dict):
        msg = "the payload is a JSON object or absent"
        raise MalformedRequestError(msg)
    if not _ORIGIN.fullmatch(origin):
        msg = "the origin is writer, mcp or hook:<gate id>"
        raise MalformedRequestError(msg)
    caller = Caller(
        run_id[:RUN_ID_LIMIT], stated_reason=stated_reason and stated_reason[:_STATED_REASON_LIMIT], origin=origin
    )
    return method, endpoint, payload, caller


def stated_head(kind: str, payload: object) -> str | None:
    sha = payload.get("sha") if kind in _SHA_KINDS and isinstance(payload, dict) else None
    return sha.lower() if isinstance(sha, str) and COMMIT_ID.fullmatch(sha.lower()) else None


def owner_body(request: HttpRequest) -> object:
    try:
        return json.loads(request.body)
    except ValueError as exc:
        msg = "the request is not JSON"
        raise MalformedOwnerRequestError(msg) from exc


def answer_body(response: httpx.Response) -> object:
    try:
        return response.json()
    except ValueError:
        return response.text
