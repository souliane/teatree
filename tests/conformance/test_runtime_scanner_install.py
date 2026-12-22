"""The runtime image installs the push scanner through the same release pin as the local hook."""

from pathlib import Path

from scripts.hooks.gitleaks import IMAGE_CACHE
from teatree.deploy_layout import RUNTIME_DOCKERFILE


def test_runtime_build_executes_the_pinned_installer() -> None:
    image = (Path(__file__).resolve().parents[2] / RUNTIME_DOCKERFILE).read_text()
    steps = [line for line in image.replace("\\\n", " ").splitlines() if line.startswith("RUN ")]
    installers = [step for step in steps if "scripts/hooks/gitleaks.py" in step and " version" in step]

    assert len(installers) == 1
    assert f"XDG_CACHE_HOME={IMAGE_CACHE.parent} " in installers[0]
    assert "github.com/gitleaks/gitleaks/releases" not in image
