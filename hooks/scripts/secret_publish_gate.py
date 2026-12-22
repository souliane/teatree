"""PreToolUse: refuse a command whose text carries a high-confidence secret.

A credential is blocked on every surface and every destination, private repositories
included.

Cold-import safe like its siblings: the module top imports only stdlib and
``hooks/scripts`` siblings; the ``teatree.hooks`` leaves are read inside the handler after
the shared bootstrap puts ``src`` on ``sys.path``. A command the scanner fails on is refused,
since nobody can say it carries no secret. Only an installation whose scanner cannot be
imported lets commands through, and says so on stderr: there every command would be refused,
the repair included.
"""

import sys

from hooks.scripts.managed_repo import teatree_src_on_path as _teatree_src_on_path
from hooks.scripts.pretooluse_deny import emit_pretooluse_deny

_CREDENTIAL_DENY = (
    "BLOCKED: a high-confidence secret (token / key / private-key block) was detected in the "
    "command. Secrets are blocked on every surface, including a private repo — remove "
    "the credential before posting."
)


_UNSCANNED_DENY = (
    "BLOCKED: the secret scan could not read this command ({error}), so whether it carries a credential is unknown. "
    "Put a long text in a file and pass the file, or split the command, and run it again."
)


def _carries_secret(tool_input: dict) -> bool:
    from teatree.hooks import _command_parser, publish_surface  # noqa: PLC2701 — the one command parser of the hooks

    return publish_surface.contains_secret(_command_parser.extract_secret_scan_text(tool_input.get("command", "")))


def _refuse(reason: str) -> bool:
    return emit_pretooluse_deny(reason, gate_id="secret_publish")


def handle_block_secret_in_publish(data: dict) -> bool:
    """Refuse a Bash command whose publish surfaces carry a high-confidence secret."""
    tool_name = data.get("tool_name", "")
    tool_input = data.get("tool_input") or {}
    if tool_name != "Bash" or not isinstance(tool_input, dict):
        return False
    try:
        with _teatree_src_on_path():
            found = _carries_secret(tool_input)
    except ImportError as exc:
        sys.stderr.write(
            f"[teatree] NOTE: the secret scanner cannot be imported ({type(exc).__name__}); "
            "this command was let through unscanned. Repair the installation.\n"
        )
        return False
    except Exception as exc:  # noqa: BLE001 — whatever the scan failed on, the command stays unread
        return _refuse(_UNSCANNED_DENY.format(error=type(exc).__name__))
    return _refuse(_CREDENTIAL_DENY) if found else False
