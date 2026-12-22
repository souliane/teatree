"""No two skills the factory can load answer to one bare name.

A plugin skill sharing a bare name with a declared external one
shadows it at load time and satisfies its provisioning probe, so the other copy is
silently never used.
"""

from collections import defaultdict
from pathlib import Path

from teatree.provisioning.declared import skills_declared_in_apm_manifest

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _skill_dir_names(root: Path) -> set[str]:
    names = {skill_md.parent.name for skill_md in root.glob("*/SKILL.md")}
    assert names, f"no skills found under {root}"
    return names


def _skill_sources() -> dict[str, set[str]]:
    return {
        "skills directory": _skill_dir_names(_REPO_ROOT / "skills"),
        "apm.yml dependency": {dep.name for dep in skills_declared_in_apm_manifest(_REPO_ROOT / "apm.yml")},
    }


def test_every_skill_bare_name_has_exactly_one_source() -> None:
    owners: defaultdict[str, list[str]] = defaultdict(list)
    for source, names in _skill_sources().items():
        for name in names:
            owners[name].append(source)

    assert {name: sources for name, sources in owners.items() if len(sources) > 1} == {}
