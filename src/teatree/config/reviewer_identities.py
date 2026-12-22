"""The config tier of the independent-checker allowlist.

maker≠checker is enforced against a free-text ``reviewer_identity``. The harness
recognises a reviewer by ROLE (``teatree.core.models.merge_clear.REVIEWER_ROLE_COMPONENTS``),
which covers the factory's own agents but not a human, whose handle carries no role word.
This module is the data half: the identities THIS deployment additionally trusts as
independent checkers are the owner's own handles (``user_identity_aliases``) and the handles
its overlay's registry lists as reviewers.

Fail-closed: an unconfigured deployment resolves to the EMPTY set, so admission falls
back to the role-token harness alone — never to "trust every unrecognised identity".
"""

from teatree.config.derived_fields import registered_reviewer_handles
from teatree.config.resolution import resolved_overlay_name
from teatree.config.settings import UserSettings


def effective_independent_reviewer_identities(settings: UserSettings) -> frozenset[str]:
    """The config-tier extra reviewer allowlist, keyed the way verdicts are keyed.

    Entries are canonicalized through the same strip + whitespace-collapse + casefold
    ``normalize_reviewer_identity`` applies to a recorded ``reviewer_identity``, so a
    configured ``"Octocat"`` matches a verdict recorded as ``"octocat "``. Blank
    entries are dropped so a stray ``""`` in the config can never read as a wildcard
    that matches an identity the caller failed to supply.
    """
    configured = (*settings.user_identity_aliases, *registered_reviewer_handles(resolved_overlay_name(None)))
    return frozenset(" ".join(entry.split()).casefold() for entry in configured if entry.strip())
