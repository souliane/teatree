import subprocess
from pathlib import Path

from teatree.types import RawAPIDict


class GitForge:
    """A real git repository that answers the two forge reads a push comparison needs, as GitLab does."""

    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self._git("init", "-q", "-b", "main")
        self._git("config", "user.email", "t@example.invalid")
        self._git("config", "user.name", "t")

    def _git(self, *args: str, check: bool = True) -> str:
        done = subprocess.run(["git", "-C", str(self.root), *args], capture_output=True, text=True, check=check)
        return done.stdout

    def checkout(self, branch: str, *, new: bool = False) -> None:
        self._git("checkout", "-q", *(["-b"] if new else []), branch)

    def merge_resolving(self, other: str, resolution: dict[str, str]) -> str:
        """Merge *other* into the checked-out branch, settling every conflict with *resolution*."""
        self._git("merge", "-q", "--no-commit", "--no-ff", other, check=False)
        for name, text in resolution.items():
            (self.root / name).write_text(text, encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", f"merge {other}")
        return self.head

    @property
    def head(self) -> str:
        return self._git("rev-parse", "HEAD").strip()

    def commit(self, files: dict[str, str | None], message: str = "c") -> str:
        for name, text in files.items():
            path = self.root / name
            if text is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", message)
        return self.head

    def merge_side_branch(self, files: dict[str, str | None]) -> str:
        self._git("checkout", "-q", "-b", "side")
        self.commit(files, "side")
        self._git("checkout", "-q", "main")
        self._git("merge", "-q", "--no-ff", "-m", "merge side", "side")
        return self.head

    def compare(self, base: str, head: str) -> RawAPIDict:
        commits = [
            {"id": sha, "parent_ids": parents}
            for sha, *parents in (
                line.split() for line in self._git("rev-list", "--parents", f"{base}..{head}").splitlines()
            )
        ]
        diffs: list[RawAPIDict] = []
        for line in self._git("diff", "--name-status", "-M", base, head).splitlines():
            status, *paths = line.split("\t")
            old, new = paths[0], paths[-1]
            body = self._git("diff", "-M", base, head, "--", *dict.fromkeys(paths)).splitlines()
            start = next((index for index, text in enumerate(body) if text.startswith("@@")), len(body))
            diffs.append(
                {
                    "old_path": old,
                    "new_path": new,
                    "new_file": status == "A",
                    "deleted_file": status == "D",
                    "renamed_file": status.startswith("R"),
                    "diff": "\n".join(body[start:]),
                }
            )
        return {"commits": commits, "diffs": diffs}

    def file_text(self, path: str, ref: str) -> str:
        shown = subprocess.run(
            ["git", "-C", str(self.root), "show", f"{ref}:{path}"], capture_output=True, text=True, check=False
        )
        return shown.stdout if shown.returncode == 0 else ""
