"""The one content check every text-bearing bot post passes: a password or token shape in any sent string is refused."""

from collections.abc import Mapping

from teatree.core.publishing.slack_blocks import transmitted_strings
from teatree.utils.credential_scrub import credential_kind

CONTENT_METHODS = frozenset({"chat.postMessage", "chat.update"})


class SlackPostCarriesCredentialError(ValueError):
    def __init__(self, method: str, kind: str) -> None:
        self.kind = kind
        super().__init__(f"refused {method}: the text carries {kind}; the value is not repeated here")


def refuse_credential_post(method: str, payload: Mapping[str, object]) -> None:
    if method not in CONTENT_METHODS:
        return
    if kind := credential_kind("\n".join(transmitted_strings(dict(payload)))):
        raise SlackPostCarriesCredentialError(method, kind)
