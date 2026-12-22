"""PreToolUse: Python work waits until the skills suggested for it are loaded.

The demand is ``<session>.pending``, what is loaded ``<session>.skills``. A demanded skill that no longer resolves is
named in a warning and dropped: the Skill tool could not load it either, so waiting for it would lock the session.
Both sides are compared against one snapshot of this plugin's skills. When that scan fails, names match verbatim: the
gate may then ask again, which its escape and kill-switch settle, but never takes one skill for another.
"""

import re
import sys

from hooks.scripts.pretooluse_deny import fail_open_or_deny
from hooks.scripts.skill_names import canonical_skill_token, skill_canon_snapshot, skill_resolves
from hooks.scripts.skill_path_probe import skill_search_dirs
from hooks.scripts.state_files import read_lines, state_file
from hooks.scripts.teatree_settings import teatree_bool_setting

# File suffixes whose Edit/Write is genuine Python/Django source work. A skill
# demand for ``/ac-python`` / ``/ac-django`` is relevant only to these; a
# ``.md`` / ``.yml`` / ``.toml`` / ``.sh`` / prose edit is not, so the gate must
# not fire on it (the over-block this scope closes).
_PYTHON_SOURCE_SUFFIXES: tuple[str, ...] = (".py", ".pyi")
# A Bash command runs Python tooling when its FIRST word (after benign env /
# `cd` prefixes are not in scope here — the heuristic is conservative on the
# leading verb) is a Python interpreter / packaging / lint / type / test
# runner, or it invokes ``manage.py`` / ``setup.py``. Tightly anchored so a
# pure-git / ls / grep / markdownlint command never counts as code work.
_PYTHON_TOOL_RE: re.Pattern[str] = re.compile(
    r"(?:^|[;&|]\s*|\b)(?:"
    r"python[0-9.]*\b|uv\s+run\b|uvx\b|poetry\s+run\b|pipenv\s+run\b|"
    r"pytest\b|ruff\b|ty\s+check\b|ty-check\b|mypy\b|tox\b|"
    r"[\w./-]*manage\.py\b|[\w./-]*setup\.py\b"
    r")"
)


def _skill_gate_targets_code_work(data: dict) -> bool:
    """True iff this tool call is genuine Python/Django code work.

    The skill-loading gate demands ``/ac-python`` / ``/ac-django`` only for
    Python/Django work, so it must fire ONLY when:

    - ``Edit`` / ``Write`` touches a Python source file (``.py`` / ``.pyi``); or
    - ``Bash`` runs Python tooling (python, uv run, pytest, ruff, ty, manage.py).

    It NEVER fires on ``AskUserQuestion`` (or any other tool), nor on a
    markdown / yaml / toml / shell / prose edit, nor on a pure-git or other
    non-Python Bash command. This is the tight-scope alternative to a fuzzy
    hard-block: the gate cannot cleanly separate Python edits from docs/config/
    git work by intent text, so it keys on the concrete target instead.
    """
    tool_name = data.get("tool_name", "")
    tool_input = data.get("tool_input", {})
    if not isinstance(tool_input, dict):
        return False
    if tool_name in {"Edit", "Write"}:
        file_path = tool_input.get("file_path", "")
        if not isinstance(file_path, str):
            return False
        return file_path.endswith(_PYTHON_SOURCE_SUFFIXES)
    if tool_name == "Bash":
        command = tool_input.get("command", "")
        return isinstance(command, str) and bool(_PYTHON_TOOL_RE.search(command))
    return False


def _skill_loading_gate_enabled() -> bool:
    """Whether the skill-loading gate is enabled (default True).

    Fails OPEN to enabled on a missing/broken config so the gate keeps its
    protective default; an explicit ``false`` is the one-line kill-switch (never
    a code edit). See :func:`teatree_bool_setting` for the shared bare-boolean
    semantics.
    """
    return teatree_bool_setting("skill_loading_gate_enabled")


def handle_enforce_skill_loading(data: dict) -> bool:
    """Block Python/Django code work when *loadable* suggested skills aren't loaded.

    Scoped to genuine code work (:func:`_skill_gate_targets_code_work`): an
    ``Edit``/``Write`` of a ``.py``/``.pyi`` file or a ``Bash`` Python-tooling
    command. It NEVER fires on ``AskUserQuestion``, a docs/config/shell edit, or
    a pure-git Bash command — the over-block this scope closes.

    Fails open on a stale/unresolvable required skill (see the module
    comment above): such a name is warned about, never blocked on. A
    per-call ``[gate-escape:skill-loading-enforcement: <reason>]`` token in the tool's command/
    args is an explicit escape so a false trigger can never wedge
    the loop; a genuine intent match still hard-blocks every code-work call
    lacking that token. The ``skill_loading_gate_enabled`` kill-switch
    (``t3 <overlay> gate skill-loading disable``) is the global off-ramp the
    docs have always named for THIS gate.
    """
    session_id = data.get("session_id", "")
    if (
        not session_id
        or not _skill_gate_targets_code_work(data)
        # Last, because it is the only clause that reads the config store.
        or not _skill_loading_gate_enabled()
    ):
        return False

    pending_lines = read_lines(state_file(session_id, "pending"))
    if not pending_lines:
        return False

    owned, namespace = skill_canon_snapshot()
    loaded_canonical = {
        canonical_skill_token(s, owned, namespace) for s in read_lines(state_file(session_id, "skills"))
    }
    unloaded = [s for s in pending_lines if canonical_skill_token(s, owned, namespace) not in loaded_canonical]
    if not unloaded:
        return False

    search_dirs = skill_search_dirs()
    enforceable = [s for s in unloaded if skill_resolves(s, search_dirs)]
    stale = [s for s in unloaded if s not in enforceable]

    for name in stale:
        sys.stderr.write(
            f"WARNING: skill-loading gate skipped unresolvable skill '{name}' (not found in any skill dir).\n"
        )

    if not enforceable:
        return False

    skill_list = " ".join(f"/{s}" for s in enforceable)
    reason = (
        f"SKILL LOADING ENFORCEMENT: You MUST load these skills first: {skill_list}. "
        "Call the Skill tool for each one BEFORE calling Bash/Edit/Write. "
        "If this is a false trigger, add "
        "`[gate-escape:skill-loading-enforcement: <reason>]` to the command/args to proceed."
    )
    return fail_open_or_deny(data, reason, gate_id="skill-loading-enforcement")
