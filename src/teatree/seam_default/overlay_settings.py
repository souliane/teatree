"""The default's settings: one constant per ``OverlayConfig`` attribute, generic until an instance configures it.

Loaded by ``OverlayConfig(settings_module="teatree.seam_default.overlay_settings")``. ``UPPER_CASE`` names become
``lower_case`` attributes; ``*_PASS_KEY`` names register secret readers (e.g. ``GITLAB_TOKEN_PASS_KEY`` ->
``get_gitlab_token()``). An instance sets its own values in its ``overlays`` registry row.
"""

from typing import TypedDict

from teatree import visibility
from teatree.forge_identity import entries
from teatree.secret_store import secret_registry
from teatree.utils import forge

# ── Secrets (read from the secret store) ─────────────────────────────

GITLAB_TOKEN_PASS_KEY = entries.PAT_ENTRY
GITHUB_TOKEN_PASS_KEY = secret_registry.GITHUB_BOT.label
# The factory bot account authors the factory's own merge requests, scoped by ``get_gitlab_token_for_remote``.
GITLAB_FACTORY_BOT_TOKEN_PASS_KEY = entries.FACTORY_BOT_ENTRY
NOTION_TOKEN_PASS_KEY = secret_registry.NOTION.label
SENTRY_TOKEN_PASS_KEY = secret_registry.SENTRY.label
# Read-only mail and calendar of the person asking: one application registration, each person's own connection.
OUTLOOK_TENANT_ID_PASS_KEY = secret_registry.OUTLOOK_TENANT_ID.label
OUTLOOK_CLIENT_ID_PASS_KEY = secret_registry.OUTLOOK_CLIENT_ID.label
OUTLOOK_CLIENT_SECRET_PASS_KEY = secret_registry.OUTLOOK_CLIENT_SECRET.label

# ── Project settings ─────────────────────────────────────────────────

GITLAB_URL = forge.GITLAB_API_URL
KNOWN_VARIANTS: list[str] = []
PR_AUTO_LABELS: list[str] = []
EXCLUDE_LABELS: list[str] = []
PR_AUTO_REVIEWERS: list[str] = []
FRONTEND_REPOS: list[str] = []
# The forge scope axis: the groups ``get_workspace_repos()`` enumerates, per forge host.
OWNED_REPOS: dict[str, list[str]] = {}
PRIVACY_TRUSTED_SLACK_CHANNELS: list[str] = []
# Handle first, id when the handle does not resolve.
REVIEW_NAG_GROUP_HANDLE = ""
# The id the nag mentions when the handle does not resolve: an `S…` user group or a `U…`/`W…` user. Empty mentions
# nobody, and the nag is held.
REVIEW_NAG_FALLBACK_MENTION = ""
# The overlays the full-fleet scanners sweep, and the overlay the dogfood smoke exercises.
SCANNED_OVERLAYS = ["t3-teatree"]
DOGFOOD_SMOKE_TARGET = "t3-teatree"
# The ticket the overlay provision smoke binds against; empty keeps core's default.
DOGFOOD_SMOKE_FIXTURE_URL = ""
# Labels reserved for an independent development loop.
INTAKE_FOREIGN_LOOP_LABELS: tuple[str, ...] = ()
SWEEP_LISTING_REUSE_SECONDS = 300.0
# Seconds a job may keep an executor seat (core's DeadlinedWorker): past it the job is failed with that reason and the
# seat goes back to the pool. The stranded-branch push finishes in under five minutes when nothing hangs.
SEAT_DEADLINES: dict[str, float] = {
    "teatree.started_tickets.push_job.push_stranded_branches": 600.0,
    "teatree.started_tickets.push_job.push_interrupted_work": 600.0,
    "teatree.core.tasks.execute_teardown": 900.0,
}
# This box's `factory::<name>` label on the intake issues it works on. Set per box in the overlays
# registry row; no box name is computable, and an unset name keeps the presence sync off.
FACTORY_INSTANCE_NAME = ""
# The box owning a merge request or issue with no `factory::<name>` label; empty is none.
FACTORY_UNMARKED_OWNER = ""

# The dashboard header's name and mark (a static path; empty shows the name alone).
BRAND_TITLE = "TeaTree"
BRAND_LOGO = "dash/mark.png"

# Channels where auto-merge is never performed: always escalate to a human.
PARTNER_CHANNELS: list[str] = []

# A merge request title made from its ticket (fields `type`, `description`, `issue_url`); empty keeps the subject.
MR_TITLE_TEMPLATE = ""
# The title type of each change type a branch names; a type left out keeps the subject, an empty map takes it as named.
MR_TITLE_TYPES: dict[str, str] = {}
# Forge snippets ({"project", "id", "label"}) whose rows naming a ticket count as its recorded decisions.
DECISION_SNIPPETS: list[dict[str, str | int]] = []

# The coded GitLab write path (teatree.forge_writes): a write past either cap is refused and logged.
FORGE_WRITE_CAP_PER_ITEM_PER_HOUR = 120
FORGE_WRITE_CAP_PER_DAY = 2000
# fnmatch globs, compared without case; a label outside them is refused on create, add and remove.
FORGE_WRITE_LABEL_ALLOWLIST = [
    "needs-triage",
    "needs-info",
    "nit",
    "enforcement-gap",
    f"{visibility.LABEL_SCOPE}*",
    visibility.SMOKE_LABEL,
]

# Skills loaded in addition to the lifecycle skill, per phase.
STAGE_SKILLS: dict[str, list[str]] = {}
# Where installed skills come from, so `t3 doctor` can compare installed bytes against the reviewed ref.
SKILL_SOURCE_CLONES: list[dict[str, object]] = []
# The skills this overlay dispatches that the source above publishes.
SOURCE_PUBLISHED_SKILLS: list[str] = []
REVIEW_SKILL = ""
REVIEW_SKILL_ALTERNATES: list[str] = []

# ── Third-party services wrapped as MCP tool groups ─────────────────

# The services this overlay's work touches; teatree's MCP server registers a service's tool group only when a
# registered overlay declares it.
REQUIRED_THIRD_PARTY_SERVICES: list[str] = []
SENTRY_ORG = ""
SENTRY_URL = ""

# What the factory smoke test touches: a Notion page and Sentry project it reads, and a Notion page it writes on.
# Only a sandbox may be written; an unset one makes its entry blocked, with the fix named.
SMOKE_NOTION_PAGE = ""
SMOKE_SENTRY_PROJECT = ""
SMOKE_NOTION_SANDBOX_PAGE = ""
# The one message, by permalink, the smoke run reads with the admin's user token; empty makes its entry blocked.
SMOKE_SLACK_USER_READ_MESSAGE = ""
# The one running task, by id, the smoke run's live control checks may steer, pause and resume; empty blocks them.
SMOKE_LIVE_TASK = ""
# The test environment's sign-in page the slot's headless browser loads, never signing in; empty blocks that entry.
SMOKE_SIGN_IN_PAGE = ""


class SmokeScoreRecipe(TypedDict):
    weights: dict[str, float]
    delivery: dict[str, float]
    stability_cap: int
    autonomy_cap: int
    baseline_runs: int
    green: int
    amber: int
    cost_ceiling_usd: float


# How a smoke run becomes a 0 to 100 score: the weight of each part, the caps, the two thresholds and the cost ceiling.
SMOKE_SCORE_RECIPE: SmokeScoreRecipe = {
    "weights": {"checks": 0.40, "efficiency": 0.15, "stability": 0.15, "autonomy": 0.15, "delivery": 0.15},
    "delivery": {"mr_opened": 0.4, "merged": 0.4, "issue_closed": 0.2},
    "stability_cap": 10,
    "autonomy_cap": 5,
    "baseline_runs": 10,
    "green": 85,
    "amber": 65,
    "cost_ceiling_usd": 20.0,
}

# ── Dev environment database ─────────────────

DEV_DB_PASSWORD_PASS_KEY = secret_registry.DEV_DB_PASSWORD.label
