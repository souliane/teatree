"""The one check of a delivery's proof, constant-time: GitHub's HMAC of the raw body, GitLab's signed delivery.

GitHub signs the body alone (``X-Hub-Signature-256``). GitLab signs ``<webhook-id>.<webhook-timestamp>.<body>``
with the hook's ``whsec_`` signing key (``webhook-signature``, one or more ``v1,<base64>`` entries), so its delivery
id and time are proven too, and a delivery whose time is far from now is refused as a replay.
"""

import base64
import hashlib
import hmac
import re
from dataclasses import dataclass

from teatree.backends.gitlab.project_hooks import WHSEC_PREFIX, InvalidSigningTokenError, checked_signing_token

_GITHUB_SIGNATURE = re.compile(r"sha256=[0-9a-f]{64}")
#: How far a GitLab delivery's signed time may be from the receiver's clock, either way.
GITLAB_TOLERANCE_SECONDS = 300


def github_signed(secret: str, body: bytes, signature: str) -> bool:
    """Whether *signature* (``X-Hub-Signature-256``) is the HMAC-SHA256 of exactly *body* under *secret*."""
    if not secret or not _GITHUB_SIGNATURE.fullmatch(signature):
        return False
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(f"sha256={digest}".encode(), signature.encode())


@dataclass(frozen=True, slots=True)
class GitLabSigned:
    """What a GitLab delivery's signature covers, and the ``webhook-signature`` header that claims to sign it."""

    delivery: str
    timestamp: str
    body: bytes
    signatures: str


def gitlab_signed(secret: str, claim: GitLabSigned, *, now: float) -> bool:
    """Whether one ``v1`` entry of the claim signs its delivery id, time and body under the hook's key, near *now*."""
    try:
        key = base64.b64decode(checked_signing_token(secret).removeprefix(WHSEC_PREFIX))
    except InvalidSigningTokenError:
        return False
    if not claim.timestamp.isdecimal() or abs(now - int(claim.timestamp)) > GITLAB_TOLERANCE_SECONDS:
        return False
    message = f"{claim.delivery}.{claim.timestamp}.".encode() + claim.body
    expected = base64.b64encode(hmac.new(key, message, hashlib.sha256).digest())
    offered = (entry.removeprefix("v1,").encode() for entry in claim.signatures.split() if entry.startswith("v1,"))
    return any(hmac.compare_digest(expected, candidate) for candidate in offered)
