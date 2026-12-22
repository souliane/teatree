"""Ride the Claude subscription plans; reach for a paid lane only once they are spent.

:func:`paid_lanes` is the ONE answer to "may a run be paid for": while any subscription
login can serve it is empty, and once every login is out (:mod:`teatree.paid_gate`) it is the
paid routes ``agent_route_order`` lists after the logins, which every phase follows whatever provider
or route is configured. A refused, unreadable or unmeasured login is not a spent one. A metered provider
pin, a configured metered route and a metered harness ask :func:`metered_route_allowed`, which
is that answer plus "no subscription login is configured".

``agent_harness_provider=subscription_then_api_key`` is a POLICY, not a credential: this
module resolves it ONCE per dispatch into a concrete provider and never returns the
composite, so :data:`~teatree.core.admission.dispatch_lane.LANE_BY_PROVIDER`, the child-env
resolver and cost accounting keep seeing only values they already handle.

A subscription token held only in the environment has no health row, so for it "spent" is
the durable row: an uncleared :class:`~teatree.core.models.UsageWindowState` on the
``subscription`` lane whose cause is one of :data:`EXHAUSTION_CAUSES`. A transient 429
records ``rate_limit``, which is deliberately absent from that set.

A metered key the provider refuses, for credit or access, is set aside (:meth:`SignerRefusal.spend`) under the
rule of :mod:`teatree.credential_health`: the next dispatch rotates to another key, and with none left the task
waits for the plan window's reset. A person's own key is never set aside.
"""

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from typing import TYPE_CHECKING

from django.core.cache import cache
from django.db import transaction
from django.db.models import OuterRef, Q, QuerySet, Subquery

from teatree.agents.credential_owner import answers_to_own_pool, credential_owner, signer_owner
from teatree.agents.key_spending import spend_metered_key, spend_paid_order_key
from teatree.agents.personal_credential import unpinned_kind
from teatree.config import AccessRoute, AgentHarnessProvider, get_effective_settings
from teatree.config.agent_spawn import AgentRouteCandidate
from teatree.config.cross_key_consistency import PROVIDER_KEY
from teatree.config.provenance import ValueSource, resolve_settings
from teatree.core.admission.dispatch_lane import dispatch_lane
from teatree.core.models import (
    LIMIT_PARKED_PREFIX,
    AnthropicTokenUsage,
    ModeOverride,
    Task,
    TaskAttempt,
    UsageWindowState,
)
from teatree.core.models.anthropic_token_usage import HEALTH_TTL
from teatree.core.models.usage_window_state import OWN_LOGINS_PARK_MARK
from teatree.credential_config import PassPathSelector, TokenKind, api_key_lane_available, oauth_lane_available
from teatree.credential_health import none_usable
from teatree.credential_recovery import kinds_with_no_usable_account, own_pool_can_serve
from teatree.llm.anthropic_limits import LimitCause
from teatree.paid_gate import (
    ALL_ACCOUNTS_EXHAUSTED_CAUSE,
    EXHAUSTION_CAUSES,
    every_login_out,
    open_plan_window,
    paid_verdict,
)
from teatree.routed_oauth import routed_oauth_health, routed_oauth_paths
from teatree.utils.secrets import AccountPool

if TYPE_CHECKING:
    from teatree.config import UserSettings

logger = logging.getLogger(__name__)

PLANS_ONLY_MARKER = "[plans-only-retry]"

#: The route source a dispatch on the paid order records, so its attempts never mix with a configured route's.
PAID_LANE_ROUTE = "paid-lane"
_PAID_ROUTES: dict[AccessRoute, AgentRouteCandidate] = {
    AccessRoute.API_KEY: AgentRouteCandidate(
        AgentHarnessProvider.API_KEY.harness.value, "", AgentHarnessProvider.API_KEY.value
    ),
}


def plans_only(task: "Task | None") -> bool:
    return task is not None and PLANS_ONLY_MARKER in task.execution_reason


def clear_stale_exhaustion_window(window: UsageWindowState, *, scope: str | None, now: datetime) -> int | None:
    if window.cause not in EXHAUSTION_CAUSES or window.resets_at is None or window.should_clear(now):
        return None
    paths = routed_oauth_paths(scope)
    if not paths:
        return None
    route_key = sha256("\x00".join(paths).encode()).hexdigest()[:16]
    cache_key = f"usage-window-health:{window.pk}:{route_key}"
    if cache.get(cache_key) == "unhealthy":
        return None
    health = routed_oauth_health(paths, now=now)
    if health is not True:
        if health is None:
            logger.warning("Account health unreadable for usage window %s", window.pk)
        cache.set(cache_key, "unhealthy", timeout=300)
        return None
    return SubscriptionFallback(now).retire(window)


@dataclass(frozen=True, slots=True)
class SubscriptionFallback:
    """Quota and credential-pool recovery, plus the blocked-fallback diagnostic at one observed instant."""

    now: datetime

    def _recovered_login_can_serve(self, task: Task) -> bool:
        """Selection would now put this instance task on a usable login, rather than its held API pool."""
        if answers_to_own_pool(task):
            return False
        scope = task.ticket.overlay or ""
        provider = resolve_credential_provider(
            get_effective_settings(scope or None).agent_harness_provider, scope=scope, now=self.now, task=task
        )
        return provider in {None, AgentHarnessProvider.SUBSCRIPTION_OAUTH} and oauth_lane_available(scope=scope)

    def _parked(self) -> QuerySet[Task]:
        latest_error = (
            TaskAttempt.objects.effective().filter(task_id=OuterRef("pk")).order_by("-pk").values("error")[:1]
        )
        return Task.objects.filter(status=Task.Status.PENDING, not_before__gt=self.now).annotate(
            latest_error=Subquery(latest_error)
        )

    def release_held_pools(self, parks: Mapping[TokenKind, str]) -> int:
        """Release exact producer park markers when their pool or the task's selected subscription recovers."""
        parked = self._parked()
        waiting = set(parked.filter(latest_error__in=parks.values()).values_list("latest_error", flat=True))
        if not waiting:
            return 0
        still_out = kinds_with_no_usable_account(self.now)
        freed = [park for kind, park in parks.items() if park in waiting and kind not in still_out]
        api_park = parks[TokenKind.API_KEY]
        plans_ready = (
            [
                task.pk
                for task in parked.filter(latest_error=api_park).select_related("ticket")
                if self._recovered_login_can_serve(task)
            ]
            if api_park in waiting
            else []
        )
        return parked.filter(Q(latest_error__in=freed) | Q(pk__in=plans_ready, latest_error=api_park)).update(
            not_before=None
        )

    def release_own_held_pools(self, parks: Mapping[TokenKind, str]) -> int:
        """Release work parked on a person's own held pool once a credential of that pool can serve again."""
        kind_of = {park: kind for kind, park in parks.items()}
        latest = TaskAttempt.objects.effective().filter(task_id=OuterRef("pk")).order_by("-pk")
        parked = (
            self._parked()
            .filter(latest_error__in=kind_of)
            .annotate(
                park_attempt=Subquery(latest.values("pk")[:1]),
                park_owner=Subquery(latest.values("account_owner")[:1]),
                repeats=Subquery(latest.values("park_repeats")[:1]),
            )
        )
        released = 0
        for pk, deadline, attempt, repeats, error, owner, requester in parked.values_list(
            "pk", "not_before", "park_attempt", "repeats", "latest_error", "park_owner", "ticket__requested_by"
        ):
            if own_pool_can_serve(kind_of[error], owner or requester, now=self.now):
                released += parked.filter(pk=pk, not_before=deadline, park_attempt=attempt, repeats=repeats).update(
                    not_before=None
                )
        return released

    def retire(self, window: UsageWindowState) -> int:
        """Clear *window*, re-arm the tasks parked behind it and lift the outage mode its park engaged."""
        with transaction.atomic():
            window.clear(self.now)
            released = self.parked_tasks().update(not_before=None)
        try:
            ModeOverride.objects.clear_auto_engaged_token_outage()
        except Exception:
            logger.warning("Could not clear token-outage override for usage window %s", window.pk, exc_info=True)
        return released

    def retire_if_outlived(self, window: UsageWindowState, *, scope: str) -> bool:
        """Retire an all-accounts window a usable login has outlived, so dispatch never waits for its reset."""
        if window.cause != ALL_ACCOUNTS_EXHAUSTED_CAUSE or subscription_lane_exhausted(scope=scope, now=self.now):
            return False
        self.retire(window)
        return True

    def parked_tasks(self) -> QuerySet[Task]:
        subscription_park = (
            Q(latest_error__startswith=f"{LIMIT_PARKED_PREFIX}subscription_session:")
            | Q(latest_error__startswith=f"{LIMIT_PARKED_PREFIX}subscription_weekly:")
            | Q(latest_error__startswith=f"{LIMIT_PARKED_PREFIX}all configured subscription accounts exhausted")
            | (
                Q(latest_error__startswith=f"{LIMIT_PARKED_PREFIX}admission:")
                & (
                    Q(latest_error__contains="window on lane 'subscription' active")
                    | Q(latest_error__contains="window on lane TaskAttempt.Lane.SUBSCRIPTION active")
                )
            )
        )
        return self._parked().filter(subscription_park).exclude(latest_error__contains=OWN_LOGINS_PARK_MARK)

    def stuck_reason(self) -> str | None:
        """Why runs wait although no login can serve and an API key could, or ``None`` when that is not the case.

        Every login out with one measured spent opens the paid order, which :func:`paid_lanes` already answers.
        Here refused or unconfirmed logins leave selection empty and nothing resumes before a reset.
        """
        verdict = paid_verdict(self.now)
        if verdict.every_login_out or not none_usable(PassPathSelector.pool(TokenKind.OAUTH), self.now):
            return None
        return verdict.reason if api_key_lane_available() else None


def subscription_lane_exhausted(*, scope: str = "", now: datetime | None = None) -> bool:
    """True while an uncleared plan-exhaustion window still covers the subscription lane.

    It decides parking only; whether money may be spent is :func:`paid_lanes`.
    """
    window = open_plan_window(now)
    return window is not None and (
        window.cause != ALL_ACCOUNTS_EXHAUSTED_CAUSE or not oauth_lane_available(scope=scope)
    )


def _persons_key(task: Task) -> str:
    return credential_owner(task).key


def _persons_provider(task: Task) -> AgentHarnessProvider:
    if unpinned_kind(_persons_key(task)) is TokenKind.OAUTH:
        return AgentHarnessProvider.SUBSCRIPTION_OAUTH
    return AgentHarnessProvider.API_KEY


def paid_lanes(
    settings: "UserSettings | None", *, task: "Task | None" = None, now: datetime | None = None
) -> tuple[AgentRouteCandidate, ...]:
    """The paid order a run may follow now, or empty while it may not be paid for.

    A plans-only retry and work a person started on their own credential are never paid for. Each lane keeps
    the run's own model; the order is ``agent_route_order`` as written now, so a change reaches the next selection.
    """
    if settings is None or plans_only(task) or answers_to_own_pool(task) or not every_login_out(now):
        return ()
    return tuple(_PAID_ROUTES[route] for route in map(AccessRoute, settings.agent_route_order) if route in _PAID_ROUTES)


def metered_route_allowed(
    settings: "UserSettings | None", *, task: "Task | None" = None, now: datetime | None = None
) -> bool:
    """Whether a route that bills per token may run: the paid order is open, or no subscription login is configured."""
    if plans_only(task):
        return False
    return bool(paid_lanes(settings, task=task, now=now)) or paid_verdict(now).no_login


def outside_the_paid_order(
    lane: str, *, index: int, settings: "UserSettings | None", task: "Task | None" = None
) -> bool:
    """A configured route candidate on the metered lane where the paid order does not allow one at *index*."""
    return lane == TaskAttempt.Lane.METERED and (index > 0 or not metered_route_allowed(settings, task=task))


def plans_re_arm_at(now: datetime) -> datetime:
    """The soonest a subscription login is known to have room again, else the next health check."""
    rows = AnthropicTokenUsage.objects.filter(pass_path__in=PassPathSelector.pool(TokenKind.OAUTH))
    window = open_plan_window(now)
    resets = [row.frees_up_at for row in rows] + [window.resets_at if window is not None else None]
    return min((reset for reset in resets if reset is not None), default=now + HEALTH_TTL)


@dataclass(frozen=True, slots=True)
class SignerRefusal:
    """The credential a run was refused on: the run, where it signed, with what, and why it was refused."""

    task: Task
    lane: str
    signer: str
    cause: LimitCause
    pool: AccountPool | None = None

    @property
    def on_a_persons_key(self) -> bool:
        """A person's own metered key: nothing rotates and no wait mends its refusal, so the run fails."""
        if self.pool is not None:
            return self.pool.personal and self.pool.kind == TokenKind.API_KEY
        return self.lane == TaskAttempt.Lane.METERED and answers_to_own_pool(self.task)

    def spend(self, *, moment: datetime, paid: bool) -> datetime | None:
        """Set the instance credential a run was refused on aside: the metered key or the paid order's key."""
        if signer_owner(self.task, self.pool):
            return None
        scope = self.task.ticket.overlay or ""
        retry_at = spend_metered_key(scope=scope, lane=self.lane, signer=self.signer, moment=moment, cause=self.cause)
        if retry_at is None and paid and self.signer:
            return spend_paid_order_key(signer=self.signer, cause=self.cause, moment=moment)
        return retry_at


def _metered_pin(
    configured: AgentHarnessProvider, *, settings: "UserSettings", task: "Task | None", now: datetime | None
) -> AgentHarnessProvider:
    if answers_to_own_pool(task) or metered_route_allowed(settings, task=task, now=now):
        return configured
    logger.info(
        "agent_harness_provider=%s is a metered pin and a login can serve (%s); the dispatch rides the subscription",
        configured.value,
        paid_verdict(now).reason,
    )
    return AgentHarnessProvider.SUBSCRIPTION_OAUTH


def _shipped_default_without_a_login(scope: str, now: datetime | None) -> bool:
    """Whether the provider is the shipped default on an install with no subscription login to pin."""
    return (
        paid_verdict(now).no_login
        and resolve_settings([PROVIDER_KEY], scope=scope)[PROVIDER_KEY].source is ValueSource.CODE_DEFAULT
    )


def _plans_first(
    scope: str, *, settings: "UserSettings", task: "Task | None", now: datetime | None
) -> AgentHarnessProvider | None:
    if _shipped_default_without_a_login(scope, now):
        if task is not None and answers_to_own_pool(task):
            return _persons_provider(task)
        stored_key = PassPathSelector.pool(TokenKind.API_KEY) and api_key_lane_available(scope=scope)
        return AgentHarnessProvider.API_KEY if stored_key else None
    if answers_to_own_pool(task) or not metered_route_allowed(settings, task=task, now=now):
        return AgentHarnessProvider.SUBSCRIPTION_OAUTH
    if api_key_lane_available(scope=scope):
        return AgentHarnessProvider.API_KEY
    logger.warning(
        "agent_harness_provider=%s, no subscription login can serve (%s), and no metered "
        "credential is usable for scope %r (anthropic_api_key_pass_paths routes nothing "
        "usable and ANTHROPIC_API_KEY is unset or spent); the lane stays on the plans and "
        "parks until the window re-arms",
        AgentHarnessProvider.SUBSCRIPTION_THEN_API_KEY.value,
        paid_verdict(now).reason,
        scope,
    )
    return AgentHarnessProvider.SUBSCRIPTION_OAUTH


def resolve_credential_provider(
    configured: AgentHarnessProvider | None,
    *,
    scope: str,
    now: datetime | None = None,
    task: "Task | None" = None,
) -> AgentHarnessProvider | None:
    """The CONCRETE provider a dispatch authenticates with, given the *configured* one.

    A metered provider pin is the admin's choice of lane only while a paid route is allowed
    (:func:`metered_route_allowed`); until then it resolves to the subscription, as an unset provider does
    on an explicit plans-only retry. Work a person started keeps the pin: it names their own key, which is
    theirs to spend. The composite answers
    :attr:`~teatree.config.AgentHarnessProvider.API_KEY` only while BOTH halves hold — :func:`metered_route_allowed`
    AND the metered lane is usable in *scope* — and
    :attr:`~teatree.config.AgentHarnessProvider.SUBSCRIPTION_OAUTH` otherwise. The composite the install
    never chose (the shipped default) takes the instance's stored key at once while no subscription login is
    configured, and answers ``None`` with no stored key either: the ambient auth applies. Every other value is returned
    unchanged. A dispatched run takes the paid order before this is asked; it answers the system passes.

    The unusable-meter fallback is what makes the composite safe to configure before an API
    key is: the lane then parks behind its window exactly as a plans-only deployment does,
    so flipping the setting can never convert a quiesce into a terminal failure. It is
    warned rather than silent, because a factory that believes it has a fallback and does
    not is worth saying out loud.
    """
    metered_pin = configured is not None and dispatch_lane(provider=configured, metered_harness=False) == (
        TaskAttempt.Lane.METERED
    )
    if plans_only(task) and (metered_pin or configured in {None, AgentHarnessProvider.SUBSCRIPTION_THEN_API_KEY}):
        return AgentHarnessProvider.SUBSCRIPTION_OAUTH
    settings = get_effective_settings(scope or None)
    if configured is not None and metered_pin:
        return _metered_pin(configured, settings=settings, task=task, now=now)
    if configured is not AgentHarnessProvider.SUBSCRIPTION_THEN_API_KEY:
        return configured
    return _plans_first(scope, settings=settings, task=task, now=now)
