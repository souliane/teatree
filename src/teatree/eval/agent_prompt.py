"""The system prompt sent to an eval agent and hashed for verdict reuse."""

from collections.abc import Callable
from pathlib import Path

from teatree.eval.context_budget import extract_sections
from teatree.eval.models import EvalSpec
from teatree.eval.production_hooks import teatree_root
from teatree.eval.prompt_framing import LIVE_ENV_FRAMING
from teatree.eval.under_load import build_system_prompt

SKILL_CATALOG_FIXTURE_RELATIVE_PATH = ("evals", "fixtures", "skill_catalog")


def core_skill_catalog(root: Path | None = None) -> Path:
    return (root or teatree_root()).joinpath(*SKILL_CATALOG_FIXTURE_RELATIVE_PATH)


def catalog_input_directories(root: Path, skills: tuple[str, ...]) -> tuple[Path, ...]:
    return (*(root / "skills" / name for name in skills), root / ".claude-plugin")


def scenario_skill_catalog_roots(spec: EvalSpec, *, is_file: Callable[[Path], bool] = Path.is_file) -> tuple[Path, ...]:
    if not spec.available_skills:
        return ()
    core_root = teatree_root().resolve()
    core_scenario = spec.source_path.resolve().is_relative_to(core_root / "evals" / "scenarios")
    roots = []
    for root in spec.source_path.resolve().parents:
        if root == core_root and core_scenario:
            continue
        *skills, metadata = catalog_input_directories(root, spec.available_skills)
        if is_file(metadata / "plugin.json") and any(is_file(skill / "SKILL.md") for skill in skills):
            roots.append(root)
    return tuple(roots)


def agent_path_inputs(agent_path: str, spec_dir: Path | None, *, working_dir: Path | None = None) -> tuple[Path, ...]:
    """Paths that can affect this prompt, in lookup order. The last is the runner's selected path."""
    path = Path(agent_path).expanduser()
    if path.is_absolute():
        return (path,)
    searched: list[Path] = []
    for root in (spec_dir, working_dir or Path.cwd(), teatree_root()):
        if root is not None:
            candidate = root / path
            searched.append(candidate)
            if candidate.is_file():
                return tuple(searched)
    return (*searched, working_dir / path if working_dir is not None else path)


def resolve_agent_path(agent_path: str, spec_dir: Path | None = None) -> Path:
    return agent_path_inputs(agent_path, spec_dir)[-1]


def load_agent_definition(agent_path: str, agent_sections: tuple[str, ...] = (), spec_dir: Path | None = None) -> str:
    resolved = resolve_agent_path(agent_path, spec_dir)
    if not resolved.is_file():
        msg = f"Agent definition not found: {agent_path}"
        raise FileNotFoundError(msg)
    text = resolved.read_text(encoding="utf-8")
    if not text.strip():
        msg = f"Agent definition is empty: {resolved}"
        raise ValueError(msg)
    if agent_sections:
        return extract_sections(text, agent_sections)
    return text


def scenario_system_prompt(spec: EvalSpec) -> str:
    clean_room_prompt = load_agent_definition(spec.agent_path, spec.agent_sections, spec.source_path.parent)
    return build_system_prompt(spec, clean_room_prompt=clean_room_prompt + LIVE_ENV_FRAMING)
