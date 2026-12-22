from pathlib import Path

from tests._git_repo import make_git_repo
from tests._git_repo import run_git as git


def make_mapped_repository(tmp_path: Path) -> Path:
    make_git_repo(tmp_path)
    git(tmp_path, "remote", "add", "origin", "https://github.com/example/project.git")
    (tmp_path / "src").mkdir()
    (tmp_path / "docs").mkdir()
    for index in range(7):
        (tmp_path / f"src/p{index}.py").write_text("value = 0\n")
        (tmp_path / f"docs/p{index}.md").write_text(f"# Page {index}\n")
    git(tmp_path, "add", "--", "src", "docs")
    git(tmp_path, "commit", "-m", "Initial source")
    reviewed = git(tmp_path, "rev-parse", "HEAD")
    entries = ["[coverage]\npackage_roots = []\nloose_module_roots = []\ntop_level_dirs = []\n"]
    entries.extend(
        (
            f'[[page]]\npath = "docs/p{index}.md"\ntitle = "Page {index}"\nsummary = "Example"\n'
            f'covers = ["src/p{index}.py"]\ngenerated = []\nreviewed_at = "{reviewed}"\n'
        )
        for index in range(7)
    )
    (tmp_path / "docs/docs-map.toml").write_text("\n".join(entries))
    git(tmp_path, "add", "--", "docs/docs-map.toml")
    git(tmp_path, "commit", "-m", "Declare documentation")
    for index in range(7):
        (tmp_path / f"src/p{index}.py").write_text("value = 1\n" * (index + 1))
    git(tmp_path, "add", "--", "src")
    git(tmp_path, "commit", "-m", "Change source")
    git(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
    return tmp_path
