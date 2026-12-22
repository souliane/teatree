"""A slot's home is a tmpfs, so it starts empty: init stages a fixed list of files, and the slot copies them in."""

import os
import shutil
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

from teatree.agent_sandbox.env_scope import HOOK_REDIRECTS_FILE, hook_mirror_root
from teatree.forge_identity.forge_auth import GITLAB_HOST
from teatree.skill_support.installed_folder import INSTALLED_SKILLS_DIRNAME

TEMPLATES_SETTING = "FACTORY_AGENT_HOME_TEMPLATES"
DEFAULT_TEMPLATES = "/opt/factory/init-homes"

SEEDS: dict[str, tuple[str, tuple[str, ...]]] = {
    "claude": (
        ".claude",
        (".claude.json", "plugins", "policy-limits.json", "remote-settings.json", "settings.json", "skills"),
    ),
    "agents": (".agents", (".skill-lock.json", "skills", INSTALLED_SKILLS_DIRNAME)),
}
RAW_FORGE_GIT_HINT = "a slot has no forge login: use t3 push, or t3 teatree started_tickets fetch-refs <ticket> <ref>"
GITCONFIG = f"""[init]
\tdefaultBranch = main
[safe]
\tdirectory = *
[credential "https://{GITLAB_HOST}"]
\thelper = "!f() {{ test $1 = get && echo '{RAW_FORGE_GIT_HINT}' >&2; true; }}; f"
"""


def _present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif _present(path):
        path.unlink()


# A slot pod's home outlives the slot, so whatever already sits at a template path is replaced, never written through.
def _copy(source: Path, target: Path) -> None:
    if source.is_dir():
        if not target.is_dir() or target.is_symlink():
            _remove(target)
        target.mkdir(parents=True, exist_ok=True)
        for child in source.iterdir():
            if child.is_symlink():
                _remove(target / child.name)
                (target / child.name).symlink_to(child.readlink())
            else:
                _copy(child, target / child.name)
        shutil.copystat(source, target)
    else:
        _remove(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)


def seed_home(templates: Path, home: Path) -> None:
    for template, (directory, names) in SEEDS.items():
        for name in names:
            if _present(source := templates / template / name):
                _copy(source, home / directory / name)
    redirects = f"[include]\n\tpath = {hook_mirror_root() / HOOK_REDIRECTS_FILE}\n"
    (home / ".gitconfig").write_text(GITCONFIG + redirects, encoding="utf-8")


def stage_templates(home: Path, templates: Path) -> None:
    """Copy aside, then swap each template in by rename: a slot that seeds meanwhile never reads a partial copy."""
    templates.mkdir(parents=True, exist_ok=True)
    staging, retired = templates / ".staging", templates / ".retired"
    _remove(staging)
    _remove(retired)
    staging.mkdir()
    try:
        for template, (directory, names) in SEEDS.items():
            for name in names:
                if _present(source := home / directory / name):
                    _copy(source, staging / template / name)
    except OSError:
        _remove(staging)
        raise
    for entry in templates.iterdir():
        if entry not in {staging, retired} and not _present(staging / entry.name):
            _remove(entry)
    for staged in staging.iterdir():
        if _present(current := templates / staged.name):
            current.rename(retired)
        staged.rename(current)
        _remove(retired)
    staging.rmdir()


def templates_dir(env: Mapping[str, str]) -> Path:
    return Path(env.get(TEMPLATES_SETTING, DEFAULT_TEMPLATES))


def main(argv: Sequence[str] | None = None) -> int:
    match list(sys.argv[1:] if argv is None else argv):
        case ["seed", templates, home]:
            seed_home(Path(templates), Path(home))
        case ["stage", templates]:
            stage_templates(Path.home(), Path(templates))
        case ["stage"]:
            stage_templates(Path.home(), templates_dir(os.environ))
        case _:
            sys.stderr.write("usage: home seed <templates> <home> | home stage [<templates>]\n")
            return 64
    return 0


if __name__ == "__main__":
    sys.exit(main())
