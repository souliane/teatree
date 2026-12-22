"""Settings of the core suite's test overlay — configure like Django settings.py.

Plain constants for static values. For secrets, specify the ``pass`` key
and OverlayConfig will read it at runtime.
"""

# ── Code host ───────────────────────────────────────────────────────

GITLAB_TOKEN_PASS_KEY: str = "gitlab/pat"

# Opt-in and off: enabling it needs the full owned host/namespace list declared first, in the DB overlays registry.
REQUIRE_OWNED_REPO_APPROVAL: bool = False

# ── Workflow ────────────────────────────────────────────────────────


# Default = close-on-merge: a merged teatree PR systematically closes its
# referenced issue. Suppression is the exception, opted into per-PR via
# ``Ticket.extra['more_prs_coming']`` (a declared partial, or an umbrella
# with remaining tracked scope). See ``should_close_ticket``.
MR_CLOSE_TICKET: bool = True

# ── Third-party services wrapped as MCP tool groups ────────────────

# The services this overlay's work actually touches: Slack (notify DMs, review broadcasts). The MCP
# server registers a service's tool group only when a registered overlay
# declares it here (or via the ``overlays`` DB registry row override).
REQUIRED_THIRD_PARTY_SERVICES: list[str] = ["slack"]

# ── Review ──────────────────────────────────────────────────────────

# The per-ticket deep-review skill, promoted from a DB row to this public
# overlay code default (the value is already the public architectural-review
# skill). Reviewer dispatch resolves ``review_skill``
# through env -> DB(overlay) -> DB(global) -> THIS code default -> the "" dataclass
# default, so a ``ConfigSetting`` row still overrides it and the DB stays the home
# for any per-machine change.
REVIEW_SKILL: str = "architectural-review"

# ── Companion skills ────────────────────────────────────────────────

# Skills loaded alongside the active lifecycle skill for every task in this
# overlay. Teatree posts structured output to Slack (notify DMs, loop digests),
# so the slack-formatting reference rides along so a dispatched worker builds
# native table blocks + fence fallbacks rather than hand-rolled pipe tables.
COMPANION_SKILLS: list[str] = ["slack-formatting"]
