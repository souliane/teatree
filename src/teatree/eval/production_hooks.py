"""Production-hook wiring shared by the SDK and direct-model eval runners.

A ``production_hooks`` scenario measures the model+hook SYSTEM that ships, not
the raw model. Three shared seams make that real:

*   :func:`hooked_settings` — the ``--settings`` blob that registers the shipped
    factory hook set (``hooks/factory-hooks.json``) in the SDK child, as a factory
    home's settings do;
*   :func:`hooked_env` — redirects the hook/loop state roots into the sandbox home
    so the gates fire against fresh, owner-less state and never pollute the host;
*   :func:`has_hook_events` — the fail-loud signal that the hook set genuinely
    registered (its absence on a hooked run means the lane silently degraded
    back to raw-model measurement).

The SDK passes the settings through :func:`teatree.eval.api_runner.build_sdk_options`;
the CLI-free runner executes the same hook set through
:mod:`teatree.eval.production_hook_bridge`.
"""

import json
from pathlib import Path

from claude_agent_sdk import Message
from claude_agent_sdk.types import HookEventMessage

from teatree.hooks._shell_lexer import split_words
from teatree.llm.claude_settings_template import factory_hook_settings


class PluginRootUnresolvedError(RuntimeError):
    """The hooked lane cannot turn the shipped hook set into runnable hook commands."""


def teatree_root() -> Path:
    """Return the teatree repo root (parent of ``src/teatree``)."""
    return Path(__file__).resolve().parents[3]


def hooked_settings() -> str:
    """The ``--settings`` blob carrying the shipped hook set, every command proven to resolve."""
    return json.dumps(factory_hook_settings(preflighted_plugin_root()))


def hook_script_paths(root: Path) -> set[Path]:
    """Every hook command's script path, rooted at *root*."""
    return {
        Path(split_words(str(hook["command"]))[0])
        for entries in factory_hook_settings(root)["hooks"].values()
        for entry in entries
        for hook in entry["hooks"]
        if hook.get("type") == "command"
    }


def preflighted_plugin_root() -> Path:
    """The absolute root every hook command runs a script of, proven to resolve.

    A command naming a script that does not exist dies at ``Hook cancelled`` for every
    gate, and the scenarios time out at ``initialize`` — six behavioural reds for one
    wiring fault. Raising here makes the lane fail loudly with the unresolved path named.
    """
    root = teatree_root()
    unresolved = sorted(str(path) for path in hook_script_paths(root) if not path.is_file())
    if unresolved:
        msg = (
            f"production_hooks lane is unwired: the hook set rooted at {root} leaves these hook "
            f"commands unrunnable: {unresolved}. Every shipped gate would die at "
            "'Hook cancelled' and the lane would report behavioural reds for a wiring fault."
        )
        raise PluginRootUnresolvedError(msg)
    return root


def hooked_env(env: dict[str, str], home: str) -> dict[str, str]:
    """Return *env* with the state roots inside *home*.

    :func:`~teatree.eval.isolation.isolated_claude_env` redirects
    HOME/XDG_CONFIG_HOME/CLAUDE_CONFIG_DIR, but the loop-owner registry the
    Stop gate consults resolves via ``XDG_DATA_HOME`` (else ``$HOME/.local/share``)
    and the hook state dir via ``T3_HOOK_STATE_DIR`` /
    ``FACTORY_CLAUDE_STATUSLINE_STATE_DIR`` — an INHERITED real value would let the
    developer's LIVE loop-owner registry make ``_session_drives_loop(eval-session)``
    False, silently SKIPPING the Stop gate (a spurious raw-model measurement) and
    polluting host hook state. Pinning those five at the sandbox home gives the gate a
    fresh, owner-less registry so it fires, and keeps eval hook state off the host.
    """
    hooked = dict(env)
    base = Path(home)
    # Keep this explicit sandbox distinct from ``$HOME/.local/share``.  The
    # latter is the canonical location by definition, and worktree code refuses
    # it even when HOME itself is temporary; an explicit sibling proves this is
    # the eval-owned data root rather than the user's control DB.
    hooked["XDG_DATA_HOME"] = str(base / "xdg-data")
    # An explicit XDG_DATA_HOME under a linked worktree is intentionally rejected
    # by the canonical-DB guard unless the caller also names an isolated teatree
    # data root.  Without this pin, cold hook imports fail and safety gates degrade
    # to their fail-closed branch (for example, harmless ``Bash true`` is mistaken
    # for an unknown raw merge).  The SDK and direct-model adapters share this env.
    hooked["T3_DATA_DIR"] = str(base / "teatree-data")
    hooked["T3_LOOP_REGISTRY_DIR"] = str(base / "loop-registry")
    hooked["T3_HOOK_STATE_DIR"] = str(base / "hook-state")
    hooked["FACTORY_CLAUDE_STATUSLINE_STATE_DIR"] = str(base / "statusline-state")
    return hooked


def has_hook_events(messages: list[Message]) -> bool:
    """Whether the captured stream carries ANY production-hook lifecycle event.

    The presence of even one ``HookEventMessage`` (started OR response) proves the
    shipped hook set registered and fired under the eval wiring; its
    total absence on a ``production_hooks`` run is the silent-degradation signal the
    fail-loud ``hooks_not_registered`` guard catches.
    """
    return any(isinstance(message, HookEventMessage) for message in messages)
