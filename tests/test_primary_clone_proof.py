"""Only the installed source root, not an arbitrary Git clone, may reach the control DB."""

import ast
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from teatree.config.control_database import URL_SETTING
from teatree.generation import CLONE_DIR_ENV
from teatree.paths import ResolvedDataDir, UnverifiedCanonicalDbAccessError, resolve_data_dir
from tests._git_repo import make_git_repo, run_git
from tests.conformance._src_tree import every_src_module


@pytest.mark.parametrize("kind", ["one-commit", "full-review-clone", "forged-git", "nested-extract"])
def test_unregistered_code_is_refused_even_when_git_resolves_a_commit(tmp_path: Path, kind: str) -> None:
    primary = make_git_repo(tmp_path / "primary")
    scratch = tmp_path / "review"
    if kind == "full-review-clone":
        run_git(tmp_path, "clone", "-q", str(primary), str(scratch))
    elif kind == "forged-git":
        (scratch / ".git" / "objects").mkdir(parents=True)
        (scratch / ".git" / "refs" / "heads").mkdir(parents=True)
        (scratch / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        (scratch / ".git" / "refs" / "heads" / "main").write_text("junk\n")
    elif kind == "nested-extract":
        scratch = primary / "scratch-review"
        scratch.mkdir()
    else:
        make_git_repo(scratch)
    with pytest.raises(UnverifiedCanonicalDbAccessError, match=str(scratch)):
        resolve_data_dir(env={"FACTORY_CLONE_DIR": str(primary)}, home=tmp_path / "home", repo_root=scratch)


def test_registered_source_is_accepted_without_parsing_its_ref_storage(tmp_path: Path) -> None:
    primary = tmp_path / "primary"
    (primary / ".git" / "reftable").mkdir(parents=True)
    (primary / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    actual = resolve_data_dir(env={"FACTORY_CLONE_DIR": str(primary)}, home=tmp_path / "home", repo_root=primary)
    assert actual == ResolvedDataDir(tmp_path / "home" / ".local" / "share" / "teatree", auto_isolated=False)


def test_review_clone_process_cannot_write_into_the_protected_control_state(tmp_path: Path) -> None:
    primary = make_git_repo(tmp_path / "primary")
    scratch = tmp_path / "review"
    run_git(tmp_path, "clone", "-q", str(primary), str(scratch))
    package = scratch / "src" / "teatree"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    source = Path(__file__).resolve().parents[1] / "src" / "teatree"
    for name in ("paths.py", "generation.py", "git_sha.py", "mount_identity.py"):
        shutil.copy2(source / name, package / name)
    protected = tmp_path / "protected-control"
    protected.mkdir()
    env = dict(
        os.environ,
        HOME=str(tmp_path / "home"),
        PYTHONPATH=str(scratch / "src"),
        FACTORY_CLONE_DIR=str(primary),
        T3_CONTROL_DB_DIR=str(protected),
    )
    for key in ("XDG_DATA_HOME", URL_SETTING, "FACTORY_SRC_DIR", "FACTORY_GENERATION"):
        env.pop(key, None)
    script = (
        "from pathlib import Path; import os; "
        "from teatree.paths import resolve_data_dir, control_state_dir_in; "
        "data = resolve_data_dir(env=dict(os.environ), home=Path.home(), repo_root=Path.cwd()); "
        'state = control_state_dir_in(data.path, env=os.environ); (state / "unmerged-branch.spool").write_text("x")'
    )
    result = subprocess.run(
        [sys.executable, "-P", "-S", "-c", script], cwd=scratch, env=env, capture_output=True, text=True, check=False
    )
    assert list(protected.iterdir()) == []
    assert result.returncode != 0
    assert "UnverifiedCanonicalDbAccessError" in result.stderr


def test_only_the_generation_module_spells_the_clone_dir_variable() -> None:
    spellers = {
        path
        for path, tree in every_src_module()
        if any(isinstance(node, ast.Constant) and node.value == CLONE_DIR_ENV for node in ast.walk(tree))
    }

    assert spellers == {"teatree/generation.py"}
