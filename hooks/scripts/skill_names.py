"""One spelling for a skill, and whether that skill can be loaded.

The same skill reaches the state files as ``t3:rules`` (the Skill tool) and as ``rules`` (``InstructionsLoaded``, the
pending writer). The namespaced name is its identity, the bare one a lossy projection, so both sides of a match are
normalized UP to it and never stripped down: ``t3:review`` and ``other:review`` are different skills. Resolving a name
to its folder is the inverse for this plugin's own namespace only.
"""

import json
import os
from pathlib import Path

from hooks.scripts.managed_repo import teatree_src_on_path
from hooks.scripts.skill_path_probe import is_file_safe, skill_search_dirs


def _dequalify_own_namespace(segment: str) -> str:
    """Strip THIS plugin's own ``<namespace>:`` prefix from a bare skill token.

    The exact inverse of :func:`canonical_skill_token`'s promotion arm. The
    write boundary canonicalizes a plugin-owned bare name UP to
    ``<namespace>:<name>`` before it reaches ``<session>.pending``, and no skill
    directory is named that way — so without this inverse EVERY plugin-owned
    skill in ``pending`` was dropped as unresolvable and the skill-loading gate
    could never enforce one. The de-qualified name must still exist as a real
    skill dir, so nothing resolves that would not have resolved bare, and a
    foreign namespace is returned untouched (and stays unresolvable).
    """
    prefix, _, bare = segment.rpartition(":")
    return bare if prefix and bare and prefix == _plugin_namespace() else segment


def skill_resolves(name: str, search_dirs: list[Path]) -> bool:
    """True iff *name* resolves to a loadable skill in *search_dirs*.

    Resolution is deliberately CONSERVATIVE: a name resolves only when its
    own skill directory exists VERBATIM. Two shapes reach
    ``<session>.pending``. A bare name (lifecycle ``code``, framework
    ``ac-*``) matches ``<dir>/<name>/SKILL.md``. An overlay ``skill_path``
    (``skills/<skill>/SKILL.md``, emitted by the overlay generator) matches
    when the literal path is a file under a search dir (or its parent), or
    when its ``<skill>`` parent-dir name exists as a skill dir.

    A FOREIGN namespace is never ``:``-stripped — stripping would mis-resolve a
    stale ``old:code`` onto an installed bare ``code`` and re-introduce the very
    fail-closed lockout class this gate exists to prevent. Such a name is
    treated as unresolvable (fail open). The PATH-shaped branch is never
    de-qualified either: its segment is a literal DIRECTORY name, so a stale
    ``skills/<ns>:code/SKILL.md`` must not resolve onto a bare ``code``.

    The bare branch de-qualifies THIS plugin's OWN namespace
    (:func:`_dequalify_own_namespace`), which is not a relaxation but the exact
    inverse of :func:`canonical_skill_token`'s promotion arm.

    Symlinked skill dirs (the common install shape) resolve through
    ``is_file``.
    """
    stripped = name.rstrip("/")
    if stripped.endswith("/SKILL.md"):
        # Path-shaped overlay ``skill_path``: literal path, then the
        # ``<skill>`` parent-dir name — both taken verbatim.
        if any(is_file_safe(d.parent / name) or is_file_safe(d / name) for d in search_dirs):
            return True
        segment = stripped[: -len("/SKILL.md")].rsplit("/", 1)[-1]
    else:
        segment = _dequalify_own_namespace(stripped.rsplit("/", 1)[-1])
    if not segment or segment == "SKILL.md":
        return False
    return any(is_file_safe(d / segment / "SKILL.md") for d in search_dirs)


def _plugin_namespace() -> str:
    """Return this plugin's namespace from its manifest, defaulting to ``t3``.

    The Claude Code Skill tool prefixes a plugin-owned skill with the
    plugin's ``name`` (``.claude-plugin/plugin.json``) — ``rules`` is
    invoked as ``t3:rules``. Read it from the manifest so a renamed plugin
    stays correct; fall back to ``t3`` on any read failure (the hook must
    never crash).
    """
    manifest = Path(__file__).resolve().parents[2] / ".claude-plugin" / "plugin.json"
    try:
        name = json.loads(manifest.read_text(encoding="utf-8")).get("name", "")
    except (OSError, json.JSONDecodeError, AttributeError):
        return "t3"
    return name if isinstance(name, str) and name else "t3"


def _plugin_skills_dirs() -> list[Path]:
    """Directories whose skills this plugin owns (namespaces under its prefix).

    Production: the plugin's own ``skills/`` tree ONLY — never the shared
    agent install dirs (``~/.claude/skills`` carries non-plugin ``ac-*``
    skills that must stay unqualified). Tests point at a fixture tree via
    the ``T3_SKILL_SEARCH_DIRS`` override (the same seam the resolver uses),
    treating the seeded skills as plugin-owned.
    """
    override = os.environ.get("T3_SKILL_SEARCH_DIRS", "")
    if override:
        return [Path(d) for d in override.split(os.pathsep) if d]
    return [Path(__file__).resolve().parents[2] / "skills"]


def _plugin_owned_skills() -> set[str]:
    """Return the bare names of skills owned by this plugin.

    These are the names the Skill tool namespaces under
    :func:`_plugin_namespace`. A bare ``rules`` present here canonicalizes
    to ``<namespace>:rules``; a name absent here (an ``ac-*``
    installed elsewhere) is left unqualified.
    """
    owned: set[str] = set()
    for skills_root in _plugin_skills_dirs():
        try:
            owned.update(d.name for d in skills_root.iterdir() if (d / "SKILL.md").is_file())
        except OSError:
            continue
    return owned


def canonical_skill_token(name: str, owned: frozenset[str], namespace: str) -> str:
    """Canonicalize *name* against an explicit ``(owned, namespace)`` snapshot.

    PURE, TOTAL and IDEMPOTENT — ``f(f(x)) == f(x)`` for every input and it
    never raises. It takes the snapshot as arguments rather than reading the
    filesystem, so the demand side and the loaded side of a match always
    canonicalize against the SAME snapshot (no environment-dependent
    asymmetry from a flaky directory scan).

    The bare segment is the final ``/``-segment after stripping a trailing
    ``/`` and a ``/SKILL.md`` suffix. A ``:`` splits it on the LAST colon
    into ``(prefix, bare)``; with no colon ``prefix`` is empty. Then:

    - ``prefix`` non-empty → ``f"{prefix}:{bare}"`` VERBATIM. An already-qualified
    token is a fixed point; a foreign namespace is preserved, so ``other:review``
    can never equal ``t3:review`` and our own ``t3:review`` never collapses to bare.
    - ``prefix`` empty and ``bare in owned`` → ``f"{namespace}:{bare}"`` (a
    plugin-owned bare name is promoted UP to its namespace).
    - else → ``bare`` (a non-owned ``ac-*`` stays bare).

    With ``owned == frozenset()`` (the scan failed) only the promotion arm is
    disabled, so this collapses to VERBATIM equality: ``f("code") == "code"``
    and ``f("t3:code") == "t3:code"`` and the two do NOT match. That
    strict-degrade is the SAFE failure mode — it may re-block (recoverable
    via the kill-switch, the per-call token, or the deny circuit breaker),
    but it NEVER satisfies a demand for skill B with skill A.
    """
    segment = name.rstrip("/").removesuffix("/SKILL.md").rsplit("/", 1)[-1]
    if not segment:
        return ""
    if ":" in segment:
        prefix, bare = segment.rsplit(":", 1)
        if prefix:
            return f"{prefix}:{bare}"
        # Leading-colon ``:bare``: no real prefix; fall through to bare rules.
        segment = bare
        if not segment:
            return ""
    if segment in owned:
        return f"{namespace}:{segment}"
    return segment


def skill_canon_snapshot() -> tuple[frozenset[str], str]:
    """Resolve the ``(owned, namespace)`` snapshot ONCE for a gate invocation.

    Wraps the fallible owned-set scan so the resolver stays TOTAL: any read
    failure degrades to an empty set, which :func:`canonical_skill_token`
    treats as strict (verbatim) equality — the safe failure mode.
    """
    try:
        owned = frozenset(_plugin_owned_skills())
    except OSError:
        owned = frozenset()
    return owned, _plugin_namespace()


def normalize_skill_name(name: str) -> str:
    """Resolve a skill *name* UP to its fully-qualified canonical form.

    Thin WRITE-boundary wrapper over :func:`canonical_skill_token` that
    resolves the ``(owned, namespace)`` snapshot internally — writers
    (the pending writer, :func:`_record_skills`, :func:`handle_track_skill_usage`)
    are not hot, so a per-call snapshot read is fine. The MATCH boundary
    instead resolves ONE snapshot and threads it through both sides via
    :func:`canonical_skill_token` directly. NOT used for RESOLUTION (see
    :func:`skill_resolves`).
    """
    owned, namespace = skill_canon_snapshot()
    return canonical_skill_token(name, owned, namespace) or name


def resolve_skill_closure(skills: list[str]) -> list[str]:
    """Expand *skills* to their ``requires:`` dependency closure.

    Uses the real trigger index (parsed from real SKILL.md frontmatter) and
    the real :func:`teatree.skill_support.deps.resolve_requires` resolver — a loaded
    skill's transitive dependencies are genuinely active and must be tracked.
    Unknown skills (framework skills with no trigger entry) pass through
    unchanged. On any resolution failure, fall back to the input skills so
    tracking never silently drops a genuinely-loaded skill.
    """
    if not skills:
        return []

    try:
        with teatree_src_on_path():
            from teatree.skill_support.deps import resolve_requires
            from teatree.skill_support.index import build_skill_index

            index = build_skill_index(skill_search_dirs())
            return resolve_requires(skills, index)
    except Exception:  # noqa: BLE001 — crash-proof hook: any failure degrades silently, never breaks the tool call
        return list(skills)
