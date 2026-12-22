"""Publish a stand-in for the declared skill source, for the deploy-init CI lane.

Init's strict setup installs the skills the overlay's declared source publishes and refuses
the boot when a dispatched one is missing. CI cannot clone the real source, so this writes a
clone (``origin/HEAD`` set, as setup resolves it) publishing one stub ``SKILL.md`` for each
name in ``SOURCE_PUBLISHED_SKILLS`` — the overlay's explicit list, so a misspelt dispatch
name still fails the boot. Every other demand must come from what the image and ``apm.yml``
provide. ``uv run python scripts/ci/deploy_init_skill_source.py <dest>``.
"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

from teatree.seam_default.overlay_settings import SOURCE_PUBLISHED_SKILLS

CORE = Path(__file__).resolve().parents[2]
PLUGIN_SKILLS = CORE / "skills"
APM_MANIFEST = CORE / "apm.yml"


def apm_skill_names() -> set[str]:
    from teatree.provisioning.declared import skills_declared_in_apm_manifest  # after main() sandboxes the data dir

    return {skill.name for skill in skills_declared_in_apm_manifest(APM_MANIFEST)}


def _git(cwd: Path, *args: str) -> None:
    env = {**os.environ, "GIT_AUTHOR_NAME": "ci", "GIT_AUTHOR_EMAIL": "ci@example.invalid"}
    env |= {"GIT_COMMITTER_NAME": "ci", "GIT_COMMITTER_EMAIL": "ci@example.invalid"}
    subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True)


def publish(dest: Path, names: set[str]) -> None:
    with tempfile.TemporaryDirectory() as scratch:
        origin = Path(scratch) / "origin"
        origin.mkdir()
        _git(origin, "init", "-q", "-b", "main")
        for name in sorted(names):
            (origin / name).mkdir()
            (origin / name / "SKILL.md").write_text(
                f"---\nname: {name}\ndescription: deploy-init CI stand-in\n---\n\nStand-in.\n", encoding="utf-8"
            )
        _git(origin, "add", "-A")
        _git(origin, "commit", "-qm", "stand-in skills")
        dest.parent.mkdir(parents=True, exist_ok=True)
        _git(dest.parent, "clone", "-q", str(origin), str(dest))


def main(argv: list[str]) -> int:
    names = set(SOURCE_PUBLISHED_SKILLS)
    publish(Path(argv[0]).resolve(), names)
    sys.stdout.write(f"stand-in skill source published: {', '.join(sorted(names))}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
