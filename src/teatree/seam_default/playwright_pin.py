"""The Playwright version the image carries a browser for, against the one a checkout's end-to-end suite pins.

The image installs its browser with the venv's ``playwright`` package, so that package's version is the one a suite
must pin to launch it. The suite of a checkout sits in one of the ``e2e_dir`` folders the instance's ``e2e_repos``
declares.
"""

import json
import os
import re
from collections.abc import Mapping
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from teatree.config.loader import load_e2e_repos
from teatree.utils.run import run_allowed_to_fail

PLAYWRIGHT_PACKAGE = "@playwright/test"
BROWSERS_SETTING = "PLAYWRIGHT_BROWSERS_PATH"
#: The only pin read: a version number, with an optional pre-release suffix, of bounded length.
_VERSION = re.compile(r"\d{1,6}(?:\.\d{1,6}){0,3}(?:-[\w.-]{1,32})?", re.ASCII)


def image_pin(environ: Mapping[str, str] = os.environ) -> str:
    """The version the image's browser serves; ``""`` when the image carries no browser."""
    browsers = environ.get(BROWSERS_SETTING, "")
    if not browsers or not Path(browsers).is_dir():
        return ""
    try:
        return version("playwright")
    except PackageNotFoundError:
        return ""


def _pin_in(package_json: str) -> str:
    """The suite's ``@playwright/test`` version without its range mark; ``""`` unless it is a version number."""
    try:
        declared = json.loads(package_json)
    except ValueError:
        return ""
    if not isinstance(declared, dict):
        return ""
    sections = (declared.get("devDependencies"), declared.get("dependencies"))
    pinned = next((s[PLAYWRIGHT_PACKAGE] for s in sections if isinstance(s, dict) and PLAYWRIGHT_PACKAGE in s), "")
    candidate = pinned.lstrip("^~=v") if isinstance(pinned, str) else ""
    return candidate if _VERSION.fullmatch(candidate) else ""


def suite_dir(checkout: Path) -> str:
    """The declared suite folder this checkout holds a ``package.json`` in; ``""`` when it holds none."""
    folders = dict.fromkeys(repo.e2e_dir for repo in load_e2e_repos())
    return next((folder for folder in folders if (checkout / folder / "package.json").is_file()), "")


def target_pin(checkout: Path, target: str, suite: str) -> str:
    """The pin of the suite at *target* as the checkout's git knows it; ``""`` when it cannot be read."""
    shown = run_allowed_to_fail(["git", "show", f"{target}:{suite}/package.json"], cwd=checkout, expected_codes=None)
    return _pin_in(shown.stdout) if shown.returncode == 0 else ""


def target_merge_reason(worktree: str, target: str, environ: Mapping[str, str] = os.environ) -> str:
    """Why a checkout behind *target* must merge it though it merges clean: only the target pins the image's version."""
    image = image_pin(environ)
    checkout = Path(worktree)
    suite = suite_dir(checkout) if image else ""
    if not suite:
        return ""
    try:
        pinned = _pin_in((checkout / suite / "package.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        return ""
    if not pinned or pinned == image or target_pin(checkout, target, suite) != image:
        return ""
    return (
        f"{suite}/package.json pins Playwright {pinned} while the image carries Chromium for {image}, "
        f"which {target} pins: the e2e run cannot launch a browser until {target} is merged"
    )
