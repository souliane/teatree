"""The concrete invocations a documented ``t3`` command stands for, each one a command path to check."""

import re

# Tokens that terminate the command path: an ASCII/unicode ellipsis (a generic
# CLI mention, not a specific command), an angle/brace placeholder, a shell var,
# an option/flag, a redirect/pipe, or a quoted arg value. A token matching this
# is where the concrete command path ends — anything after it is an arg/flag.
PLACEHOLDER = re.compile(r"^(\.\.\.|…|<.*>|\$.*|--.*|-[A-Za-z]|\{.*\}|\|.*|>.*|\".*|'.*)$")

# A command-path segment: the shape a real typer command name takes. A first
# token that is neither this nor a placeholder is not an invocation at all (the
# entry-point spec ``t3 = t3_bootstrap:main``), so it names no command to check.
_COMMAND_WORD = re.compile(r"^[a-z][a-z0-9_-]*$")

# A slash/pipe-joined enumeration of command words — the doc shorthand for
# several sibling subcommands (``t3 loop resume/disable``, ``t3 prompts
# list|render``). Each alternative is walked separately, so a real subcommand
# hiding inside an enumeration is validated rather than skipped.
_ALTERNATION = re.compile(r"^[a-z][a-z0-9_-]*(?:[|/][a-z][a-z0-9_-]*)+$")

# The `<overlay>` slot in a `t3 <overlay> <group> <sub>` doc template is not a
# free-text argument — it is the command-path segment every overlay-scoped `t3`
# invocation carries. It resolves to a concrete overlay at runtime, so validating
# the group+sub path requires substituting it with the representative overlay the
# registry is assembled from (``teatree.cli.assemble_front_door_app`` builds
# the registry from the ``teatree`` overlay, so its ``t3 teatree …`` paths are
# what a ``t3 <overlay> …`` template must resolve against).
_REPRESENTATIVE_OVERLAY = "teatree"

# Overlay names the docs use as illustrative stand-ins. They are the same
# command-path slot as ``<overlay>`` — substituted, never skipped, so the
# group+sub path after them is still validated.
_EXAMPLE_OVERLAYS = frozenset({"acme", "example", "myoverlay"})


def _resolve_overlay_placeholder(raw: str) -> str:
    """Substitute a leading overlay slot with the representative overlay.

    ``t3 <overlay> <group> <sub>`` is the shape of nearly every overlay-scoped
    ``t3`` example in the docs; the slot is a command-path segment, not a
    free-text argument, and an illustrative overlay NAME (``t3 acme …``) is the
    same slot spelled out. Resolving either to the concrete overlay the registry
    is built from lets the group+sub path be validated against the real command
    tree instead of being short-circuited by the leading placeholder — skipping
    the whole citation would let a wrong subcommand hide behind the slot. A
    non-overlay generic mention (``t3 …``, ``t3 <command> …``) is returned
    unchanged.
    """
    toks = raw.split()
    if len(toks) > 1 and (toks[1] == "<overlay>" or toks[1] in _EXAMPLE_OVERLAYS):
        toks[1] = _REPRESENTATIVE_OVERLAY
        return " ".join(toks)
    return raw


def expand_alternations(raw: str) -> list[str]:
    """Every concrete invocation a slash/pipe enumeration in *raw* stands for.

    ``t3 loop resume/disable`` documents two commands, not one path segment
    literally named ``enable/disable``. Only command-word enumerations expand
    (:data:`_ALTERNATION`), so a filesystem path or a JSON arg value is left
    alone. A trailing shell line-continuation is dropped first — it belongs to the
    fenced block's layout, not to the command.
    """
    variants = [""]
    for tok in raw.replace("\\", " ").split():
        alternatives = tok.split("|") if "|" in tok else tok.split("/")
        parts = alternatives if _ALTERNATION.match(tok) else [tok]
        variants = [f"{prefix} {part}".strip() for prefix in variants for part in parts]
    return variants


def _is_placeholder_only(raw: str) -> bool:
    """True for a generic CLI mention whose command path names no concrete command.

    Two shapes qualify. The first token after ``t3`` is a placeholder (``t3 …``,
    ``t3 <command> …``). Or the token AFTER the overlay slot is — a
    ``t3 <overlay> <group> <sub>`` template, whose overlay
    :func:`_resolve_overlay_placeholder` substitutes upstream. An overlay is a
    command GROUP, never a leaf, so substituting it does not by itself produce a
    concrete path: checking only the first token reported that template as drift
    against every registry where the overlay is a group.
    """
    toks = raw.split()[1:]
    if not toks:
        return False
    if PLACEHOLDER.match(toks[0]) or not _COMMAND_WORD.match(toks[0]):
        return True
    return toks[0] == _REPRESENTATIVE_OVERLAY and len(toks) > 1 and bool(PLACEHOLDER.match(toks[1]))


def concrete_variants(raw: str) -> list[str]:
    variants = [_resolve_overlay_placeholder(variant) for variant in expand_alternations(raw)]
    return [variant for variant in variants if not _is_placeholder_only(variant)]
