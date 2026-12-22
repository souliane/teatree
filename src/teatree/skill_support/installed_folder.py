"""Teatree's own folder for the skills a declared source publishes, beside the harness folders, discovered by none."""

from pathlib import Path

INSTALLED_SKILLS_DIRNAME = "teatree-skills"


def installed_skills_root() -> Path:
    return Path.home() / ".agents" / INSTALLED_SKILLS_DIRNAME


def removed_copies_record() -> Path:
    """The older harness copies the last skill install removed, one path per line; absent when it removed none."""
    return installed_skills_root() / ".removed-older-copies"
