"""The single teatree session-engagement seam.

Every engagement path — a loaded ``/t3:interactive``, an ``InstructionsLoaded`` event naming it, a typed
prompt starting with the command — writes the ``.teatree-active`` marker through this ONE routine.

The marker sits in ``state_files``' folder, read at call time so a test can point it elsewhere.
"""

from hooks.scripts.skill_names import normalize_skill_name, resolve_skill_closure
from hooks.scripts.state_files import ensure_state_dir, state_file


def engage(session_id: str) -> None:
    """Mark ``session_id`` teatree-active — the one engagement writer.

    An empty ``session_id`` is a no-op (nothing to key the marker on).
    """
    if not session_id:
        return
    ensure_state_dir()
    state_file(session_id, "teatree-active").touch()


def skill_load_activates_teatree(skills: list[str]) -> bool:
    """Does loading *skills* opt the session into teatree (directly or via requires:)?

    Resolves the ``requires:`` closure against a bare-mapped copy of the input
    so a qualified Skill-tool token (``t3:dogfooding``) expands the same as its
    bare InstructionsLoaded spelling — the trigger index is bare-keyed. The bare
    mapping is scoped to this detection only; the recorded ``.skills`` closure
    keeps its own resolution + canonicalization contract.
    """
    bare = [_bare_skill_segment(s) for s in skills]
    return any(_is_teatree_skill(s) for s in resolve_skill_closure(bare))


def _is_teatree_skill(name: str) -> bool:
    return normalize_skill_name(name) in {"t3:interactive", "interactive"}


def _bare_skill_segment(name: str) -> str:
    """The skill index's key form: the bare segment after a namespace prefix.

    ``build_skill_index`` keys every entry (and its ``requires:`` members) by
    the bare skill-directory name, so a qualified Skill-tool token like
    ``t3:dogfooding`` must be mapped DOWN to ``dogfooding`` to match an index
    entry and resolve its ``requires:`` closure.
    """
    return name.rstrip("/").removesuffix("/SKILL.md").rsplit("/", 1)[-1].rsplit(":", 1)[-1]
