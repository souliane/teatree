"""The post-open route-failure classifier, extracted out of ``runner`` (module-health cap).

A credential/spawn/harness-open failure is not yet a terminal attempt — it may
still move to the next route candidate. ``_retry_route_exception`` is that one
classification, shared by every ``_or_route_retry`` call site in ``runner``.
"""

import logging
from typing import TYPE_CHECKING

from teatree.agents.harness_registry import HarnessFallbackError, HarnessFallbackKind
from teatree.agents.runner_preparation import credential_fallback_kind
from teatree.agents.runner_route_recording import RouteFailureRecord as _RouteFailureRecord
from teatree.agents.runner_route_recording import RouteFallback as _RouteFallback
from teatree.agents.runner_route_recording import park_after_route_failure as _park_after_route_failure
from teatree.agents.runner_route_recording import record_route_failure_attempt as _record_route_failure_attempt
from teatree.agents.runner_route_recording import selected_fallback_reason as _selected_fallback_reason
from teatree.agents.skill_routing import runtime_fallback_reason
from teatree.core.modelkit.task_failure_taxonomy import FailureKind, classify_failure
from teatree.llm.anthropic_limits import LimitCause
from teatree.llm.credentials import CredentialError

if TYPE_CHECKING:
    from teatree.agents.runner_preparation import Preflight as _Preflight
    from teatree.agents.runner_route_retry import RouteRetry as _RouteRetry
    from teatree.agents.spawn_payload import AgentSpawnError
    from teatree.core.models import Task, TaskAttempt

logger = logging.getLogger(__name__)

#: Refusals a harness raises before it opens a session; quota, auth and 5xx keep their own classification.
_REFUSAL_KINDS = frozenset({HarnessFallbackKind.TRANSPORT, HarnessFallbackKind.ACCESS})
_LIMIT_PREFIXES = tuple(f"{cause.value}:" for cause in LimitCause)


class HarnessRefusedBeforeOpenError(HarnessFallbackError):
    """A candidate refused the dispatch before its harness opened; the route records it ``harness_refused``."""


def _refused_before_start(exc: object) -> bool:
    """A typed transport or access refusal before any side effect, whose text no other failure kind or limit names.

    A limit cause such as ``api_credit:`` or ``provider_access_denied:`` keeps its own
    classification.
    """
    return (
        isinstance(exc, HarnessFallbackError)
        and not exc.side_effects_started
        and exc.kind in _REFUSAL_KINDS
        and not str(exc).startswith(_LIMIT_PREFIXES)
        and classify_failure(str(exc)) == FailureKind.UNCLASSIFIED
    )


def refused_before_open(exc: HarnessFallbackError) -> HarnessFallbackError:
    """Mark a refusal raised before the harness opened; one raised once it runs keeps the short route hold."""
    if not _refused_before_start(exc):
        return exc
    return HarnessRefusedBeforeOpenError(str(exc), kind=exc.kind, agent_session_id=exc.agent_session_id)


def _retry_route_exception(
    exc: "CredentialError | AgentSpawnError | HarnessFallbackError",
    *,
    task: "Task",
    preflight: "_Preflight",
    route_retry: "_RouteRetry",
    route_fallback: _RouteFallback,
) -> "TaskAttempt | None":
    fallback = _RouteFallback(
        _selected_fallback_reason(route_fallback, preflight.dispatch),
        route_fallback.source_attempt_id,
    )
    record = _RouteFailureRecord(
        str(exc),
        preflight.skills,
        fallback=fallback,
        agent_session_id=exc.agent_session_id if isinstance(exc, HarnessFallbackError) else "",
        kind=(
            exc.kind
            if isinstance(exc, HarnessFallbackError)
            else credential_fallback_kind(exc)
            if isinstance(exc, CredentialError)
            else None
        ),
        account=route_retry.account,
        pool=route_retry.pool,
        refused_before_start=isinstance(exc, HarnessRefusedBeforeOpenError),
    )
    if isinstance(exc, HarnessFallbackError) and exc.side_effects_started:
        attempt = _record_route_failure_attempt(task, preflight.dispatch, record)
        _park_after_route_failure(task, preflight.dispatch, record, phase=route_retry.phase)
        return attempt
    if preflight.dispatch.route_candidate_index is None:
        return None
    if isinstance(exc, HarnessFallbackError) or runtime_fallback_reason(exc):
        return route_retry.after(record)
    return None
