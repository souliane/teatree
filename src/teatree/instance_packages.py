"""The packages beside the core: the instance's features, its Django app and the settings seam's default.

The core imports none of them; they import the core. Every scan, boundary rule and ownership check that needs this set
reads it here, and the pin tests hold the static copies (import-linter, tach, pre-commit) equal to it.
"""

from typing import Final

from teatree.utils.django_bootstrap import SETTINGS_MODULE

INSTANCE_PACKAGES: Final[tuple[str, ...]] = (
    "agent_sandbox",
    "approvals",
    "boot",
    "box_probe",
    "brief_fencing",
    "cleanup_proof",
    "colleague_review",
    "forge_client",
    "forge_identity",
    "forge_writer",
    "forge_writes",
    "google_tokens",
    "incidents",
    "merge_critic",
    "merge_gates",
    "mutant_table",
    "notion_snapshot",
    "operators",
    "ops",
    "outlook",
    "owner_asks",
    "scorecard",
    "seam_default",
    "secret_store",
    "secret_writer",
    "session_guard",
    "slack_bot",
    "smoke",
    "source_activity",
    "started_tickets",
    "ticket_database",
    "ticket_intake",
    "user_secrets",
    "webhook_receiver",
)

#: Instance files that joined a core package because their function is that package's function.
JOINED_CORE_FILES: Final[tuple[str, ...]] = (
    "src/teatree/credential_dispatch.py",
    "src/teatree/llm/agent_models.py",
    "src/teatree/mcp/mcp_tool_errors.py",
    "src/teatree/utils/exception_chain.py",
    "src/teatree/utils/gitlab_project_path.py",
    "src/teatree/utils/peer_checked_socket.py",
)

#: The seam default's top: the composed class, its config and its facets. No other instance module imports them.
SEAM_DEFAULT_HUB: Final[tuple[str, ...]] = tuple(
    f"teatree.seam_default.{name}"
    for name in (
        "config",
        "connectors_facet",
        "database_facet",
        "deferred_hooks",
        "description_lines",
        "e2e_path_facet",
        "merge_request_facet",
        "overlay",
        "review_facet",
        "runtime_facet",
    )
)

INSTANCE_MODULES: Final[tuple[str, ...]] = tuple(f"teatree.{name}" for name in INSTANCE_PACKAGES)
#: The Django project's wiring: it names the core and the instance packages; derived settings load it by name only.
PROJECT_WIRING: Final[tuple[str, ...]] = (SETTINGS_MODULE, "teatree.urls")
INSTANCE_DIRS: Final[tuple[str, ...]] = tuple(f"src/teatree/{name}" for name in INSTANCE_PACKAGES)
