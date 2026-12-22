from collections.abc import Callable

import httpx
from django.utils import timezone

from teatree.forge_identity import Action, Identity, Refusal, ladder, resolve
from teatree.forge_identity.agreements import active_exceptions
from teatree.forge_identity.entries import user_entry
from teatree.forge_identity.introspect import UNREADABLE_ERRORS, signed_in_user
from teatree.forge_identity.sources import read_entry
from teatree.forge_identity.users import ConfiguredOperators
from teatree.forge_writer.fingerprint import fingerprint
from teatree.forge_writer.relay import ForgeWriterRelay, ForgeWriterUnavailableError
from teatree.ops.models import CapabilityFact
from teatree.secret_store.factory_secrets import FactoryStoreError
from teatree.utils.secrets import SecretStoreError


def _signs_in_as(token: str) -> str:
    try:
        return signed_in_user(token)[1]
    except UNREADABLE_ERRORS as exc:
        return f"an account that could not be read ({type(exc).__name__})"


def _token_line(kind: str, read: Callable[[], str]) -> str:
    try:
        token = read()
    except (SecretStoreError, FactoryStoreError) as exc:
        return f"{kind} token: unreadable ({type(exc).__name__})"
    if not token:
        return f"{kind} token: absent"
    return f"{kind} token: fp:{fingerprint(token)} signs in as {_signs_in_as(token)}"


def _held_tokens() -> list[str]:
    owner = ConfiguredOperators().resolve()
    lines = [_token_line("bot", lambda: ladder.bot_credential().token)]
    if owner:
        lines.append(_token_line(owner, lambda: read_entry(user_entry(owner))))
    return lines


def _fact_line(fact: CapabilityFact) -> str:
    age = (timezone.now() - fact.measured_at).total_seconds()
    verdict = "capable" if fact.capable else "denied"
    account = fact.account or "unknown"
    return (
        f"fact {fact.action} fp:{fact.token_fingerprint}: {verdict} ({fact.reason}), account {account}; age {age:.0f}s"
    )


def _writer_line() -> str:
    relay = ForgeWriterRelay.for_venue()
    if relay is None:
        return "writer user lane: no socket configured"
    try:
        return f"writer user lane: {relay.health().get('user_fallback', 'not reported')}"
    except (httpx.HTTPError, ForgeWriterUnavailableError) as exc:
        return f"writer health could not be read ({type(exc).__name__})"


def _answer(identity: Identity) -> str:
    return f"rung {identity.rung}: {identity.label} via {identity.via}"


def _opening_answer(repo: str) -> str:
    try:
        return _answer(resolve(repo, Action.MR_WRITE))
    except Refusal as refused:
        return f"refused: {refused}"


def explanation(repo: str, action: Action) -> str:
    identity = resolve(repo, action, opening=False)
    records = [
        f"exception {row.repo}: {', '.join(sorted(row.actions))} until {row.until}; {row.ref}"
        for row in active_exceptions()
        if row.repo == identity.repo
    ]
    facts = [_fact_line(fact) for fact in CapabilityFact.objects.for_project(identity.repo)]
    lines = [
        *_held_tokens(),
        *facts,
        *records,
    ]
    if action is Action.MR_WRITE:
        lines += [
            f"edit of an open merge request: {_answer(identity)}",
            f"opening a merge request over the API: {_opening_answer(repo)}",
            _writer_line(),
        ]
    else:
        lines.append(_answer(identity))
    return "\n".join(lines)
