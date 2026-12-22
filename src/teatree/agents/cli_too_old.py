"""A model the installed CLI build cannot serve, and the fallback that build took instead."""

from collections.abc import Iterable, Mapping

from teatree.core.modelkit.task_failure_taxonomy import CLI_TOO_OLD_PREFIX

#: The API's error code for a CLI build older than the requested model supports.
CLI_TOO_OLD_ERROR_CODE = "claude_code_version_too_old"


def cli_too_old_fallback(fallbacks: Iterable[Mapping[str, object]]) -> Mapping[str, object] | None:
    """The ``model_fallback`` the CLI took because its build cannot serve the requested model, else ``None``."""
    return next((event for event in fallbacks if CLI_TOO_OLD_ERROR_CODE in str(event.get("content") or "")), None)


def cli_too_old_reason(fallback: Mapping[str, object]) -> str:
    """The recorded reason: the model that refused, the one that served instead, and the CLI's own words."""
    return (
        f"{CLI_TOO_OLD_PREFIX}{fallback.get('original_model')} refused this Claude Code build; "
        f"{fallback.get('fallback_model')} served the run — {fallback.get('content')}"
    )
