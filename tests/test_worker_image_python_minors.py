"""The worker image ships, at build time, every Python minor a managed repository runs on.

A slot that lacks its repo's interpreter makes uv download one at run time: that
depends on egress, and on the cluster the slot home is emptied after every run, so the
download is lost and paid again on the next one.
"""

import re
from pathlib import Path

from teatree.deploy_layout import BASE_DOCKERFILE
from tests._ci_workflows import dockerfile_stages

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKER_DOCKERFILE = REPO_ROOT / BASE_DOCKERFILE

_PYTHON_INSTALL_RUN = re.compile(r"^RUN uv python install ((?:\d+\.\d+ )+)&&.*?(?=\n\n)", re.MULTILINE | re.DOTALL)


def _stages() -> dict[str, str]:
    return {
        stage.name: stage.instructions
        for stage in dockerfile_stages(WORKER_DOCKERFILE.read_text(encoding="utf-8"))
        if stage.name is not None
    }


def _python_install_run() -> re.Match[str]:
    match = _PYTHON_INSTALL_RUN.search(_stages()["pyenv"])
    assert match, "the pyenv stage has no `RUN uv python install <minors> && ...`"
    return match


def test_interpreter_dir_is_handed_to_the_slot_user() -> None:
    stages = _stages()
    install_dir = re.search(r"UV_PYTHON_INSTALL_DIR=(\S+)", stages["pyenv"])
    assert install_dir
    path = install_dir.group(1)
    assert f"COPY --from=pyenv --chown=factory:factory {path} {path}" in stages["factory-base"]
