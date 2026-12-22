"""The credential the automated eval lane rides, derived from ``agent_harness_provider``.

The single seam every eval chokepoint (the eval backend, the judge, the Docker auth-passthrough) resolves
through, so the lane's credential switches in one place rather than per call site.
"""

import logging
import os

from teatree.agents.credential_policy import metered_route_allowed
from teatree.config.agent_enums import AgentHarnessProvider
from teatree.config.setting_registries import AGENT_HARNESS_PROVIDER_ENV
from teatree.credential_config import active_overlay_scope, resolve_api_key_credential, resolve_subscription_credential
from teatree.llm.credentials import AnthropicApiKeyCredential, AnthropicSubscriptionCredential, Credential
from teatree.utils.eval_container import in_container

logger = logging.getLogger(__name__)

METERED_EVAL_PROVIDERS = frozenset({AgentHarnessProvider.API_KEY, AgentHarnessProvider.ANTHROPIC_API})

#: Appended to the loud failure when NO credential var reached the eval container. The
#: credential's own message names ``anthropic_oauth_pass_paths``, a host-side routing
#: setting the container cannot read — so the actionable remedy is named here instead.
_CONTAINER_MISSING_NOTE = (
    "(inside the eval container: the host forwarded no Anthropic credential var — "
    "fix the host's credential selection, not any in-container config)"
)


def _forwarded_container_credential() -> Credential:
    """The credential the HOST forwarded into the ephemeral eval container.

    Inside the container the per-account DB routing is unavailable — the container names
    no control database, so a ``ConfigSetting`` query there is a guaranteed
    ``OperationalError``, not a degraded-but-safe read.

    What makes the sniff sound is the FORWARDING, not the export: ``docker.py`` builds
    its pass-through flags from ``auth_env_vars = (credential.spec.env_var,)`` — the
    SELECTED credential's var alone — so exactly one Anthropic credential var crosses
    into the container. (``Credential.export`` does NOT strip its conflict; on a CI
    runner holding both secrets the HOST process legitimately carries both. Only the
    single-var forward narrows it.) A change that ever forwards a second credential var
    would silently flip the container's credential kind, so that one-var invariant is
    the thing to preserve.

    With NO credential var forwarded the subscription credential is returned and its
    own ``resolve`` fails loud — correct, since a container with no forwarded token
    can do nothing useful.
    """
    if os.environ.get(AnthropicApiKeyCredential.spec.env_var):
        return AnthropicApiKeyCredential()
    return AnthropicSubscriptionCredential(missing_context=_CONTAINER_MISSING_NOTE)


def resolve_eval_credential(*, kind: AgentHarnessProvider | None = None, scope: str | None = None) -> Credential:
    """The credential the automated eval lane rides, derived from ``agent_harness_provider``.

    ``kind`` is the per-run override a caller supplies; ``None`` (the default) reads the
    ``agent_harness_provider`` setting via :func:`~teatree.config.get_effective_settings`. The
    provider→credential mapping:

    *   ``None`` (no provider pinned) → subscription OAuth. The eval lane's default: it
        draws no per-token bill, so the automated lane MUST stay right-sized (a single
        effort tier, a smaller trial count, per-account routing) or a full fan-out
        throttles the plan's 5h/7d window mid-run AND starves the main loop.
    *   :attr:`AgentHarnessProvider.SUBSCRIPTION_OAUTH` → subscription OAuth.
    *   :attr:`AgentHarnessProvider.SUBSCRIPTION_THEN_API_KEY` → subscription OAuth, even
        while the plans are exhausted: an eval run is not a ``Task``, so it never takes the paid order.
    *   :attr:`AgentHarnessProvider.API_KEY` / :attr:`AgentHarnessProvider.ANTHROPIC_API`
        → the metered ``ANTHROPIC_API_KEY`` (per-token cost, no usage window), but an
        installation-wide pin only while a paid route is allowed
        (:func:`~teatree.agents.credential_policy.metered_route_allowed`); a person's own
        choice (a *kind* argument, or the ``t3 eval run --credential`` pin on the environment tier)
        is honoured and logged.
    *   :attr:`AgentHarnessProvider.OPENAI_COMPATIBLE` → subscription OAuth with a
        WARNING: the eval lane authenticates against Anthropic, so a BYOK router pin
        has no eval credential of its own; falling back keeps the lane runnable rather
        than failing a validly-configured ``pydantic_ai`` deployment.

    ``scope`` (``None``, the default) resolves to the ACTIVE OVERLAY (``T3_OVERLAY_NAME``)
    via :func:`~teatree.credential_config.active_overlay_scope`, so the per-account routing reads the
    overlay-scoped ``anthropic_oauth_pass_paths`` first and the selector's overlay→global fallback covers
    the global list. An explicit *scope* (including the global one) overrides the active-overlay default.

    In-container the whole derivation is short-circuited by :func:`_forwarded_container_credential`. The
    settings import is deferred so the eval CLI import chain stays Django-free until Django is up.
    """
    if in_container():
        return _forwarded_container_credential()
    from teatree.config import get_effective_settings

    settings = get_effective_settings()
    if scope is None:
        scope = active_overlay_scope()
    chosen_by_a_person = kind is not None or AGENT_HARNESS_PROVIDER_ENV in os.environ
    if kind is None:
        kind = settings.agent_harness_provider
    if kind in METERED_EVAL_PROVIDERS:
        if chosen_by_a_person:
            logger.info("eval lane on %s: a person's own choice of the metered key", kind.value)
        if chosen_by_a_person or metered_route_allowed(settings):
            return resolve_api_key_credential(scope=scope)
        logger.info(
            "agent_harness_provider=%s is a metered pin and a login can serve; the eval lane rides plans", kind.value
        )
    if kind is AgentHarnessProvider.OPENAI_COMPATIBLE:
        logger.warning(
            "agent_harness_provider=%s pins a non-Anthropic router; the eval lane "
            "falls back to the subscription OAuth credential",
            kind.value,
        )
    return resolve_subscription_credential(scope=scope)
