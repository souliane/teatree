import logging
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import NoReturn

import httpx
from django.db import DatabaseError
from django.utils import timezone

from teatree.forge_identity import Action, Identity, Kind, Refusal, TokenHandle, grants
from teatree.forge_identity.agreements import active_exceptions
from teatree.forge_identity.entries import FACTORY_BOT_ACCOUNT, user_entry
from teatree.forge_identity.introspection import introspection_for
from teatree.forge_identity.merge_request_opening import merge_request_opening
from teatree.forge_identity.sources import read_entry
from teatree.forge_identity.types import Narrowing
from teatree.forge_identity.users import ConfiguredOperators
from teatree.forge_writer.owner_request import PERSON_RUNG
from teatree.forge_writer.venue import writes_with_its_own_login
from teatree.forge_writes.bot_authored_repos import bot_authored_slugs
from teatree.ops.models import CapabilityFact
from teatree.ops.models.capability_fact import Verdict
from teatree.seam_default.credentials import BotCredential
from teatree.seam_default.credentials import factory_bot_credential as bot_credential
from teatree.secret_store.secret_value import SecretValueError, one_line_value
from teatree.utils import secrets
from teatree.utils.forge import FORGES, forge_from_remote, unsupported_forge
from teatree.utils.git_remote import host_from_remote
from teatree.utils.gitlab_project_path import canonical_project_path, not_a_project
from teatree.utils.repo_argument import NotAProjectError, project_of_repo_argument

_DEVELOPER = 30
_DENIAL_STATUSES = frozenset({httpx.codes.UNAUTHORIZED, httpx.codes.FORBIDDEN, httpx.codes.NOT_FOUND})
_PERSON_ONLY = frozenset({Action.APPROVE, Action.MERGE})
_READING = frozenset({Action.READ, Action.HOOK_CLONE})
_PROJECT_NOT_FOUND = "project HTTP 404"


logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class BotCapability:
    capable: bool
    account: str
    reason: str
    level: int | None = None
    token: TokenHandle | None = None


def _remembered(repo: str, action: Action, token_fingerprint: str) -> BotCapability | None:
    try:
        fact = CapabilityFact.objects.fresh(repo, action.value, token_fingerprint)
    except DatabaseError:
        logger.warning("the capability facts cannot be read: measuring %s live", repo, exc_info=True)
        return None
    return BotCapability(fact.capable, fact.account, fact.reason, fact.access_level) if fact else None


def _remember(repo: str, action: Action, token_fingerprint: str, measured: BotCapability) -> None:
    try:
        verdict = Verdict(measured.capable, measured.level, measured.account, measured.reason)
        CapabilityFact.objects.record(repo, action.value, token_fingerprint, verdict)
    except DatabaseError:
        logger.warning("the capability fact for %s could not be recorded", repo, exc_info=True)


def _bot_credential(repo: str, action: Action, forge: str, *, reads_only: bool) -> BotCredential:
    credential = bot_credential(forge, repo, reading=action in _READING)
    return credential if credential.reads_only or not reads_only else BotCredential("")


def _bot(repo: str, action: Action, forge: str, *, reads_only: bool = False) -> BotCapability:
    if forge == "gitlab" and repo in bot_authored_slugs() and action is not Action.READ and not reads_only:
        return BotCapability(capable=True, account="factory bot", reason="configured Developer repository")
    answering = introspection_for(forge).FORGE_NAME
    try:
        credential = _bot_credential(repo, action, forge, reads_only=reads_only)
        if not credential.token:
            return BotCapability(capable=False, account="factory bot", reason="no bot token")
        handle = TokenHandle(credential.token, forge=forge)
        known = _remembered(repo, action, handle.fingerprint)
        if known is None:
            try:
                known = _measure_twice(repo, credential, action, forge)
            except httpx.TransportError as exc:
                known = _last_known_capable(repo, action, handle.fingerprint, exc, answering)
                if known is None:
                    raise
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                if status in {httpx.codes.UNAUTHORIZED, httpx.codes.FORBIDDEN}:
                    reason = f"{answering} answered HTTP {status}"
                    _remember(
                        repo,
                        action,
                        handle.fingerprint,
                        BotCapability(capable=False, account="factory bot", reason=reason),
                    )
                raise
            else:
                _remember(repo, action, handle.fingerprint, known)
    except (httpx.HTTPError, secrets.SecretStoreError, ValueError, TypeError, KeyError) as exc:
        return BotCapability(
            capable=False,
            account="factory bot",
            reason=f"could not establish the bot capability ({type(exc).__name__})",
        )
    return replace(known, token=handle)


def _measure_twice(repo: str, credential: BotCredential, action: Action, forge: str) -> BotCapability:
    try:
        return _measure(repo, credential, action, forge)
    except httpx.TransportError as exc:
        answering = introspection_for(forge).FORGE_NAME
        logger.warning(
            "%s did not answer the probe of %s (%s): measuring once more", answering, repo, type(exc).__name__
        )
        return _measure(repo, credential, action, forge)


def _last_known_capable(
    repo: str, action: Action, token_fingerprint: str, cause: Exception, answering: str
) -> BotCapability | None:
    if action is not Action.READ:
        return None
    try:
        fact = CapabilityFact.objects.last_measured(repo, action.value, token_fingerprint)
    except DatabaseError:
        logger.warning("the capability facts cannot be read: no last known answer for %s", repo, exc_info=True)
        return None
    if fact is None or not fact.capable:
        return None
    measured = fact.measured_at.isoformat(timespec="minutes")
    reason = f"{fact.reason}, last measured {measured}; {answering} did not answer ({type(cause).__name__})"
    return BotCapability(capable=True, account=fact.account, reason=reason, level=fact.access_level)


def _measure(repo: str, credential: BotCredential, action: Action, forge: str) -> BotCapability:
    asked = introspection_for(forge)
    if not asked.project_visible(repo, credential.token):
        return BotCapability(capable=False, account="factory bot", reason=_PROJECT_NOT_FOUND)
    minimum = 20 if action in _READING else _DEVELOPER
    if credential.level is not None:
        level = credential.level
        return BotCapability(level >= minimum, credential.account, f"{credential.account} at level {level}", level)
    user_id, account = asked.signed_in_user(credential.token)
    level = asked.access_level(repo, credential.token, user_id)
    return BotCapability(level >= minimum, account, f"access level {level}", level)


def _refuse_unusable_entry(action: Action, repo: str, entry: str, bot: BotCapability) -> NoReturn:
    if action is Action.READ and bot.reason == _PROJECT_NOT_FOUND:
        grants.ask_for_access(
            action,
            repo,
            "the project does not exist or the factory bot cannot see it",
            remedy=(
                "check the path (projects/<id> or the group listing); "
                f"if it exists, give {FACTORY_BOT_ACCOUNT} Reporter"
            ),
        )
    grants.ask_for_access(action, repo, f"{entry} is missing or malformed; bot: {bot.reason}", remedy=f"store {entry}")


def _operator(repo: str, action: Action) -> str:
    account = ConfiguredOperators().resolve()
    if not account:
        grants.ask_for_access(
            action,
            repo,
            "no admin in the operator registry holds the merge pool",
            remedy=f"configure an active operator; store {user_entry('ACCOUNT')}",
        )
    return account


def _hold_a_product_merge_request(repo: str) -> None:
    if not (opening := merge_request_opening(repo)).by_api:
        grants.ask_for_access(Action.MR_WRITE, repo, opening.held_because, remedy=opening.remedy)


def _merge_request_by_writer(repo: str, bot: BotCapability) -> Identity:
    reason = f"the bot cannot ({bot.reason}); the writer's person lane"
    return _by_writer(_operator(repo, Action.MR_WRITE), repo, Action.MR_WRITE, reason)


def _user(repo: str, action: Action, bot: BotCapability, forge: str, *, opening: bool) -> Identity:
    if action is Action.MR_WRITE and forge == "gitlab":
        if opening:
            _hold_a_product_merge_request(repo)
        if not writes_with_its_own_login():
            return _merge_request_by_writer(repo, bot)
    record = next((row for row in active_exceptions() if row.repo == repo and action.value in row.actions), None)
    automatic = record is None
    until = record.until if record else timezone.now().date() + timedelta(days=1)
    why = f"no active exception covers this repository and action; bot: {bot.reason}"
    account = _operator(repo, action)
    reading = action in _READING
    entry = user_entry(account, forge=forge)
    asked = introspection_for(forge)
    try:
        token = one_line_value(read_entry(entry))
        facts = asked.token_facts(token)
    except SecretValueError:
        _refuse_unusable_entry(action, repo, entry, bot)
    except (httpx.HTTPError, secrets.SecretStoreError, ValueError, TypeError, KeyError) as exc:
        grants.ask_for_access(
            action,
            repo,
            f"{entry} is missing, expired or unreadable ({type(exc).__name__})",
            remedy=f"store {entry}",
        )
    person = account if forge == "gitlab" else ConfiguredOperators().forge_login(account, forge) or facts.account
    if asked.token_class_refusal(facts, account=person, reading=reading):
        grants.ask_for_access(
            action, repo, f"{entry} has the wrong account or scopes for {action.value}", remedy=f"store {entry}"
        )
    try:
        level = asked.access_level(repo, token, facts.user_id)
    except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
        grants.ask_for_access(
            action,
            repo,
            f"repository access could not be established ({type(exc).__name__})",
            remedy=f"grant {person} access to {repo}; store {entry}",
        )
    minimum = 20 if reading else _DEVELOPER
    if level < minimum:
        grants.ask_for_access(
            action,
            repo,
            f"repository access level {level} is below {minimum}",
            remedy=f"grant {person} access level {minimum} on {repo}; store {entry}",
        )
    handle = TokenHandle(token, forge=forge)
    identity = Identity(
        Kind.USER_FALLBACK,
        person,
        repo,
        action,
        4,
        reason=bot.reason,
        fingerprint=handle.fingerprint,
        expires_on=min(until, facts.expires_on),
        token=handle,
        forge=forge,
    )
    return grants.record(identity, why=why) if automatic else identity


def _person(repo: str, action: Action, forge: str) -> Identity:
    account = ConfiguredOperators().resolve()
    if not account:
        raise Refusal(
            action,
            repo,
            "could not establish an approving identity: no admin in the operator registry holds the merge pool",
        )
    return _by_writer(account, repo, action, "owner pool", forge)


def _by_writer(account: str, repo: str, action: Action, reason: str, forge: str = "gitlab") -> Identity:
    return Identity(Kind.USER_FALLBACK, account, repo, action, PERSON_RUNG, via="writer", reason=reason, forge=forge)


def denied(identity: Identity, status: int) -> None:
    if status not in _DENIAL_STATUSES or not identity.fingerprint:
        return
    try:
        CapabilityFact.objects.deny(
            identity.repo,
            identity.action.value,
            identity.fingerprint,
            reason=f"{introspection_for(identity.forge).FORGE_NAME} answered HTTP {status}",
        )
    except DatabaseError:
        logger.warning(
            "the denial of %s on %s could not be recorded", identity.fingerprint, identity.repo, exc_info=True
        )


def _bot_with_its_token(path: str, action: Action, forge: str, *, reads_only: bool = False) -> BotCapability:
    bot = _bot(path, action, forge, reads_only=reads_only)
    if bot.capable and bot.token is None and action is Action.HOOK_CLONE:
        raw = bot_credential(forge, path, reading=True).token
        held = TokenHandle(raw, forge=forge)
        bot = replace(bot, token=held) if raw else replace(bot, capable=False, reason="no bot token")
    return bot


def _as_bot(path: str, action: Action, bot: BotCapability, forge: str) -> Identity:
    token = bot.token
    return Identity(
        Kind.BOT_ACCOUNT,
        bot.account,
        path,
        action,
        1,
        reason=bot.reason,
        token=token,
        fingerprint=token.fingerprint if token else "",
        forge=forge,
    )


def _bot_alone_refusal(path: str, action: Action, why: str) -> Refusal:
    return Refusal(
        action, path, why, tried="the factory bot alone", remedy="give the factory bot Developer access there"
    )


def choose(
    repo: str, action: Action, *, only: Narrowing | None = None, forge: str = "gitlab", opening: bool = True
) -> Identity:
    """The login for *action*; narrowed to the bot alone, the bot's own or a refusal, and no person's login is read.

    Narrowed to reads, only a credential proven unable to write anywhere, else a refusal that asks nobody for access:
    a person's token or a bot token may write, whatever its role on this one repository.

    A merge request write that is not *opening* edits one already open: the opening hold does not apply to it.

    The forge is the one a remote URL names, else *forge*: an ``owner/name`` path reads the same on either forge.
    """
    forge = (forge_from_remote(repo) if host_from_remote(repo) else "") or forge
    if forge not in FORGES:
        raise Refusal(action, "", unsupported_forge(forge, "the identity ladder", repo))
    try:
        path = canonical_project_path(project_of_repo_argument(repo))
    except NotAProjectError as exc:
        raise Refusal(action, "", str(exc)) from exc  # names no project: nothing anyone could grant
    if not path:
        raise Refusal(action, repo, not_a_project(repo))
    if action in _PERSON_ONLY:
        if only is Narrowing.BOT_ALONE:
            raise _bot_alone_refusal(path, action, "only a person may do this")
        return _person(path, action, forge)
    bot = _bot_with_its_token(path, action, forge, reads_only=only is Narrowing.READS_ONLY)
    if bot.capable:
        identity = _as_bot(path, action, bot, forge)
        return grants.record(identity, why=bot.reason) if action is Action.READ else identity
    if only is Narrowing.READS_ONLY:
        raise Refusal(action, path, f"no read-only credential ({bot.reason})", tried="the read-only rung")
    if only is Narrowing.BOT_ALONE:
        raise _bot_alone_refusal(path, action, f"the factory bot cannot ({bot.reason})")
    return _user(path, action, bot, forge, opening=opening)
