"""The model row: whether the credential a t3-teatree dispatch would use is accepted.

It resolves like a dispatch: the env token first, then the account routed in the active store, never
Secret Manager; a role that mounts no model login resolves nothing and warns. A row never carries a
CLIENT library's exception text: it can quote the request that failed, and that request carried the token.
Teatree's own probe and store errors are built from a status code, an exception type name and key names. A
failed pass read also carries stderr and GNUPGHOME, which must be removed.
"""

import os
from collections.abc import Callable
from functools import partial
from typing import Protocol

from teatree.agents.credential_policy import resolve_credential_provider
from teatree.boot.boot_model_lane import NO_MODEL_LOGIN, role_mounts_model_logins
from teatree.box_probe.box_probe_rows import AI_CREDENTIAL_CHECK, Row, State
from teatree.config import AgentHarnessProvider, get_effective_settings
from teatree.credential_config import (
    AllTokensExhaustedError,
    resolve_api_key_credential,
    resolve_subscription_credential,
)
from teatree.llm.credentials import Credential, CredentialError
from teatree.llm.rate_limits import RateLimitProbeError, read_api_key_status, read_rate_limits
from teatree.paid_gate import paid_verdict
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.utils.run import CommandFailedError
from teatree.utils.secrets import SecretStoreError

#: Anthropic's unified-window rejection means a spent plan even when the credential authenticates.
_WINDOW_SPENT = "rejected"


class CredentialResolver(Protocol):
    def __call__(self, *, scope: str) -> Credential: ...


def _metered_key_row(token: str) -> Row:
    if not paid_verdict().opens_metered:
        return Row("model", State.OK, "not probed: a subscription login can serve, so the metered key signs nothing")
    snapshot = read_api_key_status(token)
    if snapshot.out_of_credits:
        return Row(
            "model", State.RED, "the metered key authenticates but is out of credits, so every dispatched agent fails"
        )
    return Row("model", State.OK, "the metered key is accepted and funded")


def _subscription_row(token: str) -> Row:
    snapshot = read_rate_limits(token, is_oauth=True)
    if snapshot.unified_status == _WINDOW_SPENT:
        window = snapshot.representative_claim or "usage"
        return Row("model", State.RED, f"the subscription token authenticates but its {window} window is spent")
    return Row("model", State.OK, "the subscription token is accepted")


_MODEL_ROWS: dict[AgentHarnessProvider, tuple[CredentialResolver, Callable[[str], Row]]] = {
    AgentHarnessProvider.API_KEY: (resolve_api_key_credential, _metered_key_row),
    AgentHarnessProvider.ANTHROPIC_API: (resolve_api_key_credential, _metered_key_row),
    AgentHarnessProvider.SUBSCRIPTION_OAUTH: (resolve_subscription_credential, _subscription_row),
}


def _unresolved_credential_row(credential: Credential) -> Row:
    """Nothing routed and no env token is an owner action; a routed entry that reads empty is a defect."""
    if credential.routed_pass_path:
        return Row(
            "model",
            State.RED,
            f"the routed account {credential.routed_pass_path} resolves nothing from the secret store",
        )
    spec = credential.spec
    return Row(
        AI_CREDENTIAL_CHECK,
        State.RED,
        f"no AI credential configured: {spec.env_var} is unset and {spec.routing_setting} routes no account; "
        "the deploy converges, but every agent dispatch fails until a person enters their own login "
        "on the dashboard's secrets page",
    )


def _signed_row(provider: AgentHarnessProvider, credential: Credential, row_for: Callable[[str], Row]) -> Row:
    try:
        token = credential.resolve()
    except CredentialError:
        return _unresolved_credential_row(credential)
    try:
        return row_for(token)
    except RateLimitProbeError as exc:
        return Row("model", State.RED, f"the {provider.value} credential was refused: {exc}")


def _model_row_at_scope() -> Row:
    provider = resolve_credential_provider(
        get_effective_settings(FACTORY_OVERLAY).agent_harness_provider, scope=FACTORY_OVERLAY
    )
    if provider is None:
        return Row(
            "model", State.RED, "no agent_harness_provider is pinned, so a dispatched agent authenticates with nothing"
        )
    lane = _MODEL_ROWS.get(provider)
    if lane is None:
        return Row(
            "model",
            State.WARN,
            f"{provider.value} is not an Anthropic provider, so this check cannot speak for its credential",
        )
    return _lane_row(provider, *lane)


def _lane_row(provider: AgentHarnessProvider, resolver: CredentialResolver, row_for: Callable[[str], Row]) -> Row:
    if not role_mounts_model_logins():
        return Row(AI_CREDENTIAL_CHECK, State.WARN, f"{NO_MODEL_LOGIN}; run the probe in the worker")
    try:
        credential = resolver(scope=FACTORY_OVERLAY)
    except AllTokensExhaustedError as exc:
        return Row("model", State.RED, f"every routed {provider.value} account is spent: {exc}")
    return _signed_row(provider, credential, row_for)


def model_row() -> Row:
    """Whether the credential a dispatch would use is ACCEPTED — the one failure every other row reads green through."""
    return _read_from_the_store(_model_row_at_scope)


def route_rows() -> list[Row]:
    """One row per credential lane a dispatch can be routed to, pinned or not; a lane with no credential is left out."""
    lanes = {resolver: (provider, row_for) for provider, (resolver, row_for) in _MODEL_ROWS.items()}
    read = (
        (provider, _read_from_the_store(partial(_lane_row, provider, resolver, row_for)))
        for resolver, (provider, row_for) in lanes.items()
    )
    return [
        Row(f"model:{provider.value}", row.state, row.detail)
        for provider, row in read
        if row.check != AI_CREDENTIAL_CHECK
    ]


def _read_from_the_store(read: Callable[[], Row]) -> Row:
    try:
        return read()
    except SecretStoreError as exc:
        detail = str(exc)
        cause = exc.__cause__
        if isinstance(cause, CommandFailedError) and cause.cmd[:2] == ["pass", "show"]:
            stderr_lines = cause.stderr.strip().splitlines()
            if stderr_lines:
                detail = detail.replace(f": {stderr_lines[-1]} —", " —", 1)
            home = os.environ.get("GNUPGHOME")
            if home:
                detail = detail.replace(f"GNUPGHOME={home};", "GNUPGHOME=<redacted>;", 1)
        return Row("model", State.RED, f"the secret store could not be read, so the credential is unknown: {detail}")
