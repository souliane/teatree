import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from teatree.merge_gates.delta_carryover import changed_test_names, is_test_path, test_fingerprints
from teatree.utils.git_run import run, run_strict


class ChangeError(RuntimeError):
    pass


def node_id(path: str, dotted: str) -> str:
    return "::".join([path, *dotted.split(".")])


def fingerprint(tree: str) -> str:
    return hashlib.sha256(tree.encode()).hexdigest()


def default_branch_ref(repo: Path) -> str:
    named = run(repo=str(repo), args=["symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD"])
    candidates = [named, "origin/main", "origin/master"]
    for candidate in filter(None, candidates):
        if run(repo=str(repo), args=["rev-parse", "--verify", "-q", candidate]):
            return candidate
    msg = f"no default branch ref found in {repo} (tried {', '.join(filter(None, candidates))})"
    raise ChangeError(msg)


def _is_source(path: str) -> bool:
    parts = PurePosixPath(path)
    return parts.suffix == ".py" and not is_test_path(path) and "migrations" not in parts.parts


@dataclass(frozen=True, slots=True)
class ChangeSet:
    repo: Path
    head: str
    base: str
    added: Mapping[str, str]
    pool: Mapping[str, str]
    pool_files: tuple[str, ...]
    source_files: tuple[str, ...]
    blobs: Mapping[str, str]

    @classmethod
    def read(cls, repo: Path, head: str = "") -> "ChangeSet":
        repo_arg = str(repo)
        resolved = run_strict(repo=repo_arg, args=["rev-parse", head or "HEAD"])
        base = run_strict(repo=repo_arg, args=["merge-base", resolved, default_branch_ref(repo)])
        listing = run_strict(
            repo=repo_arg, args=["diff", "--name-status", "--no-renames", "--diff-filter=AM", base, resolved]
        )
        paths = [line.split("\t", 1)[1] for line in listing.splitlines() if "\t" in line]
        added: dict[str, str] = {}
        pool: dict[str, str] = {}
        test_files = [path for path in paths if is_test_path(path)]
        for path in test_files:
            after = run(repo=repo_arg, args=["show", f"{resolved}:{path}"])
            before = run(repo=repo_arg, args=["show", f"{base}:{path}"])
            fingerprints = test_fingerprints(after)
            pool |= {node_id(path, name): fingerprint(tree) for name, tree in fingerprints.items()}
            added |= {
                node_id(path, name): fingerprint(fingerprints[name]) for name in changed_test_names(before, after)
            }
        sources = tuple(path for path in paths if _is_source(path))
        blobs = {path: run_strict(repo=repo_arg, args=["rev-parse", f"{resolved}:{path}"]) for path in sources}
        return cls(repo, resolved, base, added, pool, tuple(test_files), sources, blobs)
