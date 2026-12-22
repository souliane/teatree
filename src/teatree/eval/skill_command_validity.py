"""skill-command-validity: Tier-1 deterministic command-validity eval.

A behavioral scenario grades what an agent *does*; the skill-coverage lane grades
*whether* a skill ships an eval. This lane grades the repo's *prose docs*
themselves: every backticked ``t3 …`` command a doc in :data:`DOC_GLOBS` cites —
``skills/<name>/SKILL.md`` and its nested references, the ``agents/*.md`` role
briefs, ``BLUEPRINT.md``, and the ``docs/`` tree — must resolve against the LIVE
CLI registry, and every long flag it restates must be one that command takes. A doc
that cites a ``t3`` command or flag which no longer exists in the registry is drift —
the exact "no stale references" rule in CLAUDE.md — and FAILs the lane, catching a
stale doc after a CLI rename.

The engine is pure and dependency-inverted: it takes the registry as the
``(valid_paths, group_paths, options)`` arguments (the ``teatree.cli_reference``
SSOT shape, ``{"t3 loop status", …}``) rather than importing ``teatree.cli`` —
``teatree.eval`` must not reach UP into the CLI layer. The thin CLI lane
(``teatree.cli.eval.skill_command_lane``) builds the registry from the live
typer app and injects it.

This is a Layer-1 (deterministic, free, no model) eval — no metering, no spend.
The parse + token-walk logic is the single chokepoint the doc-prose
static-invocation pytest gate (``tests/test_skill_t3_invocations.py``) also
consumes, so the regex and placeholder rules live in exactly one place.
"""

import dataclasses
import re
from collections.abc import Iterable, Mapping
from pathlib import Path

from teatree.eval.command_variants import PLACEHOLDER, concrete_variants
from teatree.eval.discovery import DEFAULT_SKILLS_DIR  # the one eval-leaf skills-dir resolver

#: The repo root the doc corpus is globbed from — ``skills/`` sits next to it.
DEFAULT_REPO_ROOT = DEFAULT_SKILLS_DIR.parent

#: Every prose corpus whose ``t3 …`` citations are gated.
DOC_GLOBS: tuple[str, ...] = ("OPERATING.md", "agents/*.md", "docs/**/*.md", "skills/*/**/*.md")

# A backticked ``t3 …`` run command inside a markdown doc. Stops at the closing
# backtick; the captured words are normalized by the token-walker afterwards.
_T3_IN_BACKTICKS = re.compile(r"`(t3 [^`]+)`")

_FENCE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")

_ENV_PREFIX = re.compile(r"^(?:[A-Za-z_]\w*=\S*\s+)+")

# What ends a fenced command line: a trailing shell comment, a pipe, a chain, or a redirect.
# A redirect needs leading whitespace so the closing `>` of an `<overlay>` placeholder stays in the command.
_COMMAND_TAIL = re.compile(r"\s+#\s|\s*(?:\||&&|;|<<)\s*|\s+[\d&]?>")


_LONG_FLAG = re.compile(r"(?<![\w-])--[a-z][a-z0-9-]*")
_END_OF_OPTIONS = re.compile(r"\s--(?:\s|$)")

#: The options each live command path takes, keyed like :data:`valid`; ``None`` for one that passes unknown ones on.
type CommandOptions = Mapping[str, frozenset[str] | None]

#: Backticked citations that legitimately do not resolve, each with the reason it
#: is exempt. Never a home for a genuinely wrong command — an entry that starts
#: resolving is stale and the anti-rot test demands its removal.
ALLOWED_NON_RESOLVING: dict[str, str] = {
    "t3 loops run": (
        "a NEGATIVE existence claim — BLUEPRINT states there is no such interval "
        "runner, so the citation is correct precisely because it does not resolve"
    ),
    "t3 speak-dm": (
        "a NEGATIVE existence claim — BLUEPRINT and the configuration appendix state "
        "this worker is retired, so the citation is correct precisely because it "
        "does not resolve"
    ),
}


@dataclasses.dataclass(frozen=True)
class CommandViolation:
    """One backticked ``t3 …`` invocation in a repo doc that does not resolve."""

    doc: str
    command: str
    stale_flags: tuple[str, ...] = ()

    def render(self) -> str:
        if self.stale_flags:
            flags = ", ".join(self.stale_flags)
            return f"FAIL {self.doc}: `{self.command}` restates {flags}, which the live command does not take"
        return f"FAIL {self.doc}: `{self.command}` does not resolve against the live CLI registry"


@dataclasses.dataclass(frozen=True)
class CommandValidityReport:
    violations: tuple[CommandViolation, ...]
    checked: int

    @property
    def ok(self) -> bool:
        return not self.violations

    def render_text(self) -> str:
        if self.ok:
            return f"skill-command-validity: {self.checked} backticked `t3 …` invocation(s) all resolve."
        lines = [violation.render() for violation in self.violations]
        lines.append(f"\nsummary: {len(self.violations)} stale `t3 …` reference(s) of {self.checked} checked")
        return "\n".join(lines)


def iter_backticked_t3_commands(text: str) -> list[str]:
    """Every backticked ``t3 …`` run command in *text* (stripped of backticks)."""
    return [m.group(1).strip() for m in _T3_IN_BACKTICKS.finditer(text)]


def iter_fenced_t3_commands(text: str) -> list[str]:
    """Every ``t3 …`` command a fenced code block runs, minus its trailing comment, pipe and line continuations."""
    commands: list[str] = []
    opener = ""
    pending = ""
    for line in text.splitlines():
        if fence := _FENCE.match(line):
            marker, rest = fence.groups()
            if not opener:
                opener = marker
            elif marker[0] == opener[0] and len(marker) >= len(opener) and not rest.strip():
                opener = ""
            pending = ""
            continue
        joined = _ENV_PREFIX.sub("", f"{pending} {line.strip().removeprefix('$ ')}".strip())
        pending = ""
        if not opener or not joined.startswith("t3 "):
            continue
        if joined.endswith("\\"):
            pending = joined.removesuffix("\\").strip()
            continue
        commands.append(_COMMAND_TAIL.split(joined)[0].strip())
    return commands


def resolve_command_path(raw: str, valid: set[str], groups: set[str]) -> str | None:
    """Token-walk a backticked invocation against the command tree.

    Descends token by token while each extends a valid path; returns the deepest
    matched valid path, or ``None`` (drift) iff the deepest matched node is a
    **group** and the next non-placeholder token does NOT extend it to a valid
    child (a typo'd/removed subcommand). A token after a **leaf** (or a
    placeholder/flag anywhere) is a normal argument, not drift. A first token
    that is itself a placeholder (``t3 …``) leaves the matched node at the root
    group ``t3`` which is not a concrete command — it resolves to ``None``
    (skipped, not a violation, by the caller). The overlay slot of a
    ``t3 <overlay> …`` template is substituted with a concrete overlay upstream
    (:func:`_resolve_overlay_placeholder`), so its group+sub path is walked here.
    """
    toks = raw.split()
    if not toks or toks[0] != "t3":
        return None
    matched = "t3"
    for tok in toks[1:]:
        if PLACEHOLDER.match(tok):
            break  # args/flags/placeholders begin — matched node stands
        nxt = f"{matched} {tok}"
        if nxt in valid:
            matched = nxt
            continue
        # `tok` does not extend `matched`. If `matched` is a group, the next word
        # was supposed to be a subcommand → drift. If it is a leaf, `tok` is a
        # positional argument → stop, matched stands.
        if matched in groups:
            return None
        break
    return matched if matched in valid else None


def _iter_repo_docs(repo_root: Path) -> Iterable[Path]:
    """Every human-authored doc in the gated corpus, deduplicated and ordered."""
    seen: set[Path] = set()
    generated = repo_root / "docs" / "generated"
    for pattern in DOC_GLOBS:
        for md in sorted(repo_root.glob(pattern)):
            if md not in seen and not md.is_relative_to(generated):
                seen.add(md)
                yield md


def _flags_not_taken(variant: str, path: str, groups: set[str], options: CommandOptions) -> list[str]:
    """The long flags *variant* restates before a bare ``--`` that neither *path* nor a parent group takes.

    A walk that stopped on a group at a placeholder subcommand names no command whose flags are known.
    """
    words = path.split()
    after = variant.split()[len(words) :]
    if path in groups and after and not after[0].startswith("-"):
        return []
    lineage = [options.get(" ".join(words[:depth]), frozenset()) for depth in range(1, len(words) + 1)]
    if None in lineage:
        return []
    taken = {"--help"}.union(*(node for node in lineage if node is not None))
    restated = _LONG_FLAG.findall(_END_OF_OPTIONS.split(f" {variant} ", maxsplit=1)[0])
    return [flag for flag in dict.fromkeys(restated) if flag not in taken]


def stale_flags(raw: str, valid: set[str], groups: set[str], options: CommandOptions) -> tuple[str, ...]:
    """Every flag *raw* restates that the live command it names does not take."""
    found: dict[str, None] = {}
    for variant in concrete_variants(raw):
        if (path := resolve_command_path(variant, valid, groups)) is not None:
            found.update(dict.fromkeys(_flags_not_taken(variant, path, groups, options)))
    return tuple(found)


def citation_resolves(raw: str, valid: set[str], groups: set[str], options: CommandOptions) -> bool | None:
    """Whether *raw* names a live command with flags it takes — ``None`` when it names none at all.

    The single per-citation verdict: the overlay slot is substituted, then every
    alternative a slash/pipe enumeration stands for must resolve, and every long flag
    it restates must be one the resolved command or a parent group takes. ``None`` is the
    skip verdict for a generic mention whose command path is a placeholder
    (``t3 …``, ``t3 <overlay> <group> <sub>``) or is not a command word at all.
    """
    concrete = concrete_variants(raw)
    if not concrete:
        return None
    return all(
        (path := resolve_command_path(variant, valid, groups)) is not None
        and not _flags_not_taken(variant, path, groups, options)
        for variant in concrete
    )


def validate_doc_commands(
    valid: set[str],
    groups: set[str],
    options: CommandOptions,
    *,
    repo_root: Path = DEFAULT_REPO_ROOT,
) -> CommandValidityReport:
    """Validate every backticked ``t3 …`` in the repo's prose docs against the registry.

    *valid* / *groups* / *options* are the live CLI registry (``command_paths`` /
    ``command_groups`` / ``command_options`` over the typer app). The corpus is :data:`DOC_GLOBS` — the
    skills tree, the ``agents/*.md`` role briefs, ``BLUEPRINT.md``, and ``docs/``
    minus the generated pages. A backticked invocation that names a concrete
    command which does not resolve, or restates a flag that command does not take, is a :class:`CommandViolation` unless
    :data:`ALLOWED_NON_RESOLVING` exempts it. ``checked`` counts the concrete
    invocations examined (placeholder mentions excluded).
    """
    violations: list[CommandViolation] = []
    checked = 0
    for md in _iter_repo_docs(repo_root):
        try:
            text = md.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for raw in (*iter_backticked_t3_commands(text), *iter_fenced_t3_commands(text)):
            resolves = citation_resolves(raw, valid, groups, options)
            if resolves is None:
                continue
            checked += 1
            if not resolves and raw not in ALLOWED_NON_RESOLVING:
                doc = md.relative_to(repo_root).as_posix()
                flags = stale_flags(raw, valid, groups, options)
                violations.append(CommandViolation(doc=doc, command=raw, stale_flags=flags))
    return CommandValidityReport(violations=tuple(violations), checked=checked)
