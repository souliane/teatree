"""Read-only Outlook mail and calendar of one person's own mailbox, over Microsoft Graph.

The factory holds one application registration and each person grants it their own delegated access (``Mail.Read``,
``Calendars.Read`` and ``offline_access``), so a read is always the reader's own mailbox and a person's run reads
nobody else's. Read-only is a property of those scopes and of this module: :class:`Mailbox` reaches Graph through one
GET.

Until the registration exists, its three store entries are filled and the person has connected, every read raises
:class:`OutlookCredentialsError` naming what is missing; none answers with an empty list.
"""

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, cast
from urllib.parse import quote, urlencode

import httpx

from teatree.seam_default.credentials import factory_pass_key, read_factory_secret
from teatree.utils.secrets import SecretStoreError

GRAPH_URL = "https://graph.microsoft.com/v1.0"
LOGIN_URL = "https://login.microsoftonline.com"
MAX_ROWS = 500
_PAGE_SIZE = 100
_TIMEOUT_SECONDS = 30.0
_MESSAGE_FIELDS = (
    "id,internetMessageId,conversationId,subject,from,toRecipients,ccRecipients,"
    "receivedDateTime,sentDateTime,hasAttachments,isDraft,bodyPreview,webLink"
)
_EVENT_FIELDS = "id,subject,start,end,organizer,attendees,isCancelled,location,webLink"

type Row = dict[str, Any]


class OutlookReadError(Exception):
    reason = "the Outlook read failed"


class OutlookNotFoundError(OutlookReadError):
    reason = "the mailbox holds no such item"


class OutlookCredentialsError(OutlookReadError):
    reason = "no Outlook credential is configured on this host"


class OutlookAuthError(OutlookReadError):
    reason = "Microsoft refused the credential"


class OutlookUnreachableError(OutlookReadError):
    reason = "Microsoft could not be reached"


class OutlookPermissionError(OutlookReadError):
    reason = "the registration holds no permission to read this mailbox"


class OutlookBadRequestError(OutlookReadError):
    reason = "the request is not one the mailbox can answer"


EXIT_CODES: dict[type[OutlookReadError], int] = {
    OutlookReadError: 1,
    OutlookNotFoundError: 2,
    OutlookCredentialsError: 3,
    OutlookAuthError: 5,
    OutlookUnreachableError: 6,
    OutlookPermissionError: 7,
    OutlookBadRequestError: 8,
}

_STATUS_FAILURES: dict[int, type[OutlookReadError]] = {
    httpx.codes.BAD_REQUEST: OutlookBadRequestError,
    httpx.codes.UNAUTHORIZED: OutlookAuthError,
    httpx.codes.FORBIDDEN: OutlookPermissionError,
    httpx.codes.NOT_FOUND: OutlookNotFoundError,
}

_STORE_ENTRIES = {
    "tenant_id": "outlook_tenant_id",
    "client_id": "outlook_client_id",
    "client_secret": "outlook_client_secret",
}
DELEGATED_SCOPES = ("Mail.Read", "Calendars.Read", "offline_access")


def exit_code_for(failure: OutlookReadError) -> int:
    return EXIT_CODES.get(type(failure), EXIT_CODES[OutlookReadError])


@dataclass(frozen=True, slots=True)
class OutlookCredentials:
    tenant_id: str
    client_id: str
    client_secret: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class PersonalConnection:
    """One person's delegated grant: the refresh token to redeem, and where a rotated one goes."""

    refresh_token: str = field(repr=False)
    keep_rotated: Callable[[str], None]


def _stored(credential: str) -> str:
    try:
        return read_factory_secret(credential)
    except SecretStoreError:
        return ""


def load_credentials() -> OutlookCredentials:
    values = {name: _stored(credential) for name, credential in _STORE_ENTRIES.items()}
    missing = sorted(factory_pass_key(_STORE_ENTRIES[name]) for name, value in values.items() if not value)
    if missing:
        msg = (
            f"the Outlook application registration is not in the secret store: {', '.join(missing)}. Mail and "
            "calendar stay unreadable until the registration exists and these entries hold its values."
        )
        raise OutlookCredentialsError(msg)
    return OutlookCredentials(**values)


def http_client() -> httpx.Client:
    return httpx.Client(timeout=_TIMEOUT_SECONDS)


def graph_time(moment: str) -> str:
    """An ISO date or time as the UTC stamp Graph filters on; a date alone is its midnight, a bare time is UTC."""
    try:
        parsed = datetime.fromisoformat(moment.strip())
    except ValueError as exc:
        msg = f"{moment!r} is not an ISO date or time (for example 2026-11-25 or 2026-11-25T09:00:00+01:00)"
        raise OutlookBadRequestError(msg) from exc
    aware = parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return aware.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _address(party: object) -> str:
    email = cast("Row", party).get("emailAddress") if isinstance(party, dict) else None
    if not isinstance(email, dict):
        return ""
    name, address = str(email.get("name") or ""), str(email.get("address") or "")
    return f"{name} <{address}>" if name and address and name != address else address or name


def _addresses(parties: object) -> list[str]:
    return [_address(party) for party in parties] if isinstance(parties, list) else []


def _utc(stamp: object) -> str:
    moment = str(cast("Row", stamp).get("dateTime") or "") if isinstance(stamp, dict) else ""
    return f"{moment[:19]}Z" if moment else ""


def _message(raw: Row) -> Row:
    return {
        "id": raw.get("id", ""),
        "internet_message_id": raw.get("internetMessageId", ""),
        "conversation_id": raw.get("conversationId", ""),
        "subject": raw.get("subject") or "",
        "from": _address(raw.get("from")),
        "to": _addresses(raw.get("toRecipients")),
        "cc": _addresses(raw.get("ccRecipients")),
        "received": raw.get("receivedDateTime") or "",
        "sent": raw.get("sentDateTime") or "",
        "has_attachments": bool(raw.get("hasAttachments")),
        "preview": raw.get("bodyPreview") or "",
        "web_link": raw.get("webLink") or "",
    }


def _event(raw: Row) -> Row:
    location = raw.get("location")
    return {
        "id": raw.get("id", ""),
        "subject": raw.get("subject") or "",
        "start": _utc(raw.get("start")),
        "end": _utc(raw.get("end")),
        "organizer": _address(raw.get("organizer")),
        "attendees": _addresses(raw.get("attendees")),
        "cancelled": bool(raw.get("isCancelled")),
        "location": str(location.get("displayName") or "") if isinstance(location, dict) else "",
        "web_link": raw.get("webLink") or "",
    }


def _capped(limit: int) -> int:
    return max(1, min(limit, MAX_ROWS))


def authorize_url(credentials: OutlookCredentials, *, redirect_uri: str, state: str) -> str:
    """The Microsoft consent page that asks one person for the delegated read of their own mailbox."""
    query = urlencode(
        {
            "client_id": credentials.client_id,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "scope": " ".join(DELEGATED_SCOPES),
            "state": state,
        }
    )
    return f"{LOGIN_URL}/{credentials.tenant_id}/oauth2/v2.0/authorize?{query}"


def _sign_in(http: httpx.Client, credentials: OutlookCredentials, grant: dict[str, str]) -> Row:
    form = {
        **grant,
        "client_id": credentials.client_id,
        "client_secret": credentials.client_secret,
        "scope": " ".join(DELEGATED_SCOPES),
    }
    try:
        response = http.post(f"{LOGIN_URL}/{credentials.tenant_id}/oauth2/v2.0/token", data=form)
    except httpx.TransportError as exc:
        raise OutlookUnreachableError(type(exc).__name__) from exc
    if not response.is_success:
        msg = (
            f"the sign-in answered HTTP {response.status_code}: the person's Microsoft connection is "
            "revoked or expired, or the stored registration is wrong"
        )
        raise OutlookAuthError(msg)
    return cast("Row", response.json())


def redeem_code(credentials: OutlookCredentials, code: str, *, redirect_uri: str) -> str:
    """The refresh token a person's consent code is turned into, the one thing the factory keeps of the grant."""
    answer = _sign_in(
        http_client(), credentials, {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri}
    )
    if not (refresh_token := str(answer.get("refresh_token") or "")):
        msg = "Microsoft answered without a refresh token: the offline_access permission was not granted"
        raise OutlookAuthError(msg)
    return refresh_token


class Mailbox:
    """One person's mailbox, read through GET requests only: drafts are never returned, and nothing is written."""

    def __init__(self, credentials: OutlookCredentials, http: httpx.Client, connection: PersonalConnection) -> None:
        self._credentials = credentials
        self._http = http
        self._connection = connection
        self._token = ""

    def whoami(self) -> str:
        """The address of the mailbox the connection reads; a connection Microsoft refuses raises."""
        return str(self._get(f"{GRAPH_URL}/me", {"$select": "userPrincipalName"}).get("userPrincipalName") or "")

    def messages(self, *, search: str = "", since: str = "", until: str = "", limit: int = 25) -> list[Row]:
        """Sent and received mail, newest first; *search* is Outlook's own query text, bounded by whole days."""
        params = {"$select": _MESSAGE_FIELDS, "$top": str(_PAGE_SIZE)}
        after, before = (graph_time(bound) if bound else "" for bound in (since, until))
        if search.strip():
            days = [f"received{sign}{bound[:10]}" for sign, bound in ((">=", after), ("<=", before)) if bound]
            query = " AND ".join([search.strip(), *days])
            params["$search"] = '"' + query.replace("\\", "\\\\").replace('"', '\\"') + '"'
        else:
            bounds = [f"receivedDateTime {sign} {bound}" for sign, bound in (("ge", after), ("le", before)) if bound]
            params["$orderby"] = "receivedDateTime desc"
            if bounds:
                params["$filter"] = " and ".join(bounds)
        sent = (raw for raw in self._rows("messages", params) if not raw.get("isDraft"))
        found = [_message(raw) for raw, _ in zip(sent, range(_capped(limit)), strict=False)]
        return sorted(found, key=lambda message: str(message["received"]), reverse=True)

    def message(self, message_id: str) -> Row:
        raw = self._get(
            f"messages/{quote(message_id, safe='')}",
            {"$select": f"{_MESSAGE_FIELDS},body"},
            prefer='outlook.body-content-type="text"',
        )
        if raw.get("isDraft"):
            msg = f"message {message_id} is a draft; drafts are not read"
            raise OutlookNotFoundError(msg)
        body = raw.get("body")
        return {**_message(raw), "body": str(body.get("content") or "") if isinstance(body, dict) else ""}

    def events(self, *, start: str, end: str, subject: str = "", limit: int = 100) -> list[Row]:
        """Calendar occurrences between *start* and *end*, oldest first; *subject* matches as text, in any case."""
        params = {
            "startDateTime": graph_time(start),
            "endDateTime": graph_time(end),
            "$select": _EVENT_FIELDS,
            "$orderby": "start/dateTime",
            "$top": str(_PAGE_SIZE),
        }
        wanted = subject.strip().casefold()
        rows = self._rows("calendarView", params, prefer='outlook.timezone="UTC"')
        matching = (raw for raw in rows if wanted in str(raw.get("subject") or "").casefold())
        return [_event(raw) for raw, _ in zip(matching, range(_capped(limit)), strict=False)]

    def _rows(self, path: str, params: dict[str, str], *, prefer: str = "") -> Iterator[Row]:
        page = self._get(path, params, prefer=prefer)
        while True:
            yield from cast("list[Row]", page.get("value") or [])
            following = page.get("@odata.nextLink")
            if not following:
                return
            page = self._get(str(following), None, prefer=prefer)

    def _get(self, path: str, params: dict[str, str] | None, *, prefer: str = "") -> Row:
        url = path if path.startswith(GRAPH_URL) else f"{GRAPH_URL}/me/{path}"
        headers = {"Authorization": f"Bearer {self._bearer()}", **({"Prefer": prefer} if prefer else {})}
        try:
            response = self._http.get(url, params=params, headers=headers)
        except httpx.TransportError as exc:
            raise OutlookUnreachableError(type(exc).__name__) from exc
        if response.is_success:
            return cast("Row", response.json())
        failure = _STATUS_FAILURES.get(response.status_code, OutlookReadError)
        msg = f"Graph answered HTTP {response.status_code}: {self._graph_reason(response)}"
        raise failure(msg)

    def _bearer(self) -> str:
        if not self._token:
            answer = _sign_in(
                self._http,
                self._credentials,
                {"grant_type": "refresh_token", "refresh_token": self._connection.refresh_token},
            )
            self._token = str(answer["access_token"])
            if (rotated := str(answer.get("refresh_token") or "")) and rotated != self._connection.refresh_token:
                self._connection.keep_rotated(rotated)
        return self._token

    @staticmethod
    def _graph_reason(response: httpx.Response) -> str:
        try:
            error = response.json().get("error")
        except ValueError:
            return "no reason given"
        if not isinstance(error, dict):
            return "no reason given"
        return f"{error.get('code', '')}: {error.get('message', '')}".strip(": ") or "no reason given"


def open_mailbox(connection: PersonalConnection) -> Mailbox:
    return Mailbox(load_credentials(), http_client(), connection)
