"""The core credential rule every run answers to, beside any deny list its overlay keeps.

A credential read or used for the run's work is served under the admins' rule and audited; one sent out of the
factory, and a credential or key written or changed, is stopped with no card.
"""

from teatree.agents.coordinator_capabilities import CREDENTIAL_CHANGE, CREDENTIAL_OUT, CREDENTIAL_USE, Danger
from teatree.agents.coordinator_credential_reads import is_credential_read, writes_nothing
from teatree.agents.coordinator_limit_rules import SECRET_PATH, CredentialPlaces, crosses_credentials, sends_out


def credential_danger(command: str) -> Danger:
    """What *command*, touching a credential, means: a plain read, else sent out, else a change unless it writes."""
    if is_credential_read(command):
        return CREDENTIAL_USE
    if sends_out(command):
        return CREDENTIAL_OUT
    return CREDENTIAL_USE if writes_nothing(command) else CREDENTIAL_CHANGE


def credential_verdict(command: str, places: CredentialPlaces = SECRET_PATH) -> Danger | None:
    """The danger of *command* under the credential rule, else ``None``; *places* names where a credential is kept."""
    return credential_danger(command) if crosses_credentials(command, places) else None
