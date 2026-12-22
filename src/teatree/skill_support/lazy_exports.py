"""The package facade's symbols, each loaded from its defining submodule on first use."""

from importlib import import_module

PACKAGE = "teatree.skill_support"

DEFINED_IN = {
    "DEFAULT_SKILLS_DIR": "index",
    "SkillLoadingPolicy": "loading",
    "SkillSelectionResult": "loading",
    "companion_suggestions": "deps",
    "load_skill_delegation": "map",
    "parse_skill_delegation_map": "map",
    "render_skill_delegation_map": "map",
    "resolve_all": "deps",
    "resolve_requires": "deps",
    "validate_directory": "schema",
    "validate_skill_md": "schema",
    "validate_skill_refs": "ref_validator",
}


def __getattr__(name: str) -> object:
    if (module := DEFINED_IN.get(name)) is None:
        msg = f"module {PACKAGE!r} has no attribute {name!r}"
        raise AttributeError(msg)
    return getattr(import_module(f"{PACKAGE}.{module}"), name)
