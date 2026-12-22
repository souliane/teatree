import os
import subprocess
import sys
from pathlib import Path

from teatree.config.checkout_roots import checkout_roots


def test_cold_hook_resolves_base_without_django(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[2]
    script = """
import importlib.abc
import sys

class BlockDjango(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "django" or fullname.startswith("django."):
            raise ModuleNotFoundError(name=fullname)
        return None

sys.meta_path.insert(0, BlockDjango())
from teatree.config.checkout_roots import checkout_roots
print(checkout_roots().durable[0])
"""
    env = dict(os.environ, PYTHONPATH=str(root / "src"), HOME=str(tmp_path / "home"))
    result = subprocess.run([sys.executable, "-c", script], env=env, text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(tmp_path / "home" / "workspace" / "t3-workspaces")


def test_the_only_durable_root_is_the_worktree_base_and_symlinks_resolve_into_it(tmp_path: Path) -> None:
    home = tmp_path / "home"
    base = home / "workspace" / "t3-workspaces"
    base.mkdir(parents=True)
    alias = tmp_path / "alias"
    alias.symlink_to(base)
    roots = checkout_roots(home=home, disposable=())

    assert roots.durable == (base.resolve(),)
    assert roots.allows(alias / "ticket" / "repo", durable=True)
    assert not roots.allows(tmp_path / "elsewhere", durable=True)


def test_a_sibling_sharing_a_root_name_prefix_is_not_inside_the_root(tmp_path: Path) -> None:
    home = tmp_path / "home"
    roots = checkout_roots(home=home, disposable=())

    assert roots.allows(home / "workspace" / "t3-workspaces" / "ticket", durable=True)
    assert not roots.allows(home / "workspace" / "t3-workspaces-evil" / "ticket", durable=True)


def test_durable_refusal_omits_disposable_remedy(tmp_path: Path) -> None:
    roots = checkout_roots(home=tmp_path / "home", disposable=())

    assert "temp root" not in roots.refusal(tmp_path / "outside", durable=True)
    assert "temp root" in roots.refusal(tmp_path / "outside")


def test_disposable_and_harness_roots_are_allowed_for_matching_context(tmp_path: Path) -> None:
    home = tmp_path / "home"
    clone = home / "workspace" / "repo"
    temp = tmp_path / "temp"
    roots = checkout_roots(home=home, source_clone=clone, disposable=(temp,))

    assert roots.allows(temp / "review")
    assert not roots.allows(temp / "review", durable=True)
    assert roots.allows(clone / ".claude" / "worktrees" / "agent")
    assert not roots.allows(clone / ".claude" / "worktrees" / "agent", durable=True)
