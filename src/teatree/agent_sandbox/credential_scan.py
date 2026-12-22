"""gitleaks over the commits a push would deliver: the one secret scan of every push the factory makes.

gitleaks lets a line out of its findings when the line carries its inline allow marker. A commit of the pushed
range that adds such a line refuses the push: an exception lives in the reviewed rules file the scan reads, never
in the pushed lines themselves.
"""

import json
import os
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import cast

from teatree.hooks.pushed_text import marked_paths, marker_refusal
from teatree.paths import teatree_source_root
from teatree.utils import git_run
from teatree.utils.git_default_branch import default_branch_or_empty
from teatree.utils.git_forge import ForgeGit
from teatree.utils.run import CommandFailedError, TimeoutExpired, run_allowed_to_fail

type Finding = dict[str, object]

IMAGE_TREE = teatree_source_root()
WRAPPER_PATH = "scripts/hooks/gitleaks.py"
WRAPPER = IMAGE_TREE / WRAPPER_PATH
FINDINGS_EXIT = 3
SCAN_TIMEOUT_SECONDS = 300.0
STOCK_RULES = "[extend]\nuseDefault = true\n"
# Only what a merge resolution adds: gitleaks skips a combined diff, and -m re-reads what the merge brought in.
MERGE_DIFF = "--remerge-diff"
EVERY_FILE_AS_TEXT = "--text"
CONFIG_NAME = ".gitleaks.toml"
IGNORE_NAME = ".gitleaksignore"
#: Every file the gate reads from the image's tree: the image must carry each, or every push is refused.
IMAGE_TREE_FILES = (WRAPPER_PATH, CONFIG_NAME, IGNORE_NAME)
# gitleaks exits 0 when its own `git log` fails, and says so only in an ERR line.
ERROR_MARK = "ERR"
FROM_REF_NAME = "PRE_COMMIT_FROM_REF"
TO_REF_NAME = "PRE_COMMIT_TO_REF"
REFUSED_STATUS = 1
RULES_ROUTE = "a value the scan must let through is listed in the rules file the scan reads, never marked in its line"


class ScanFailedError(RuntimeError):
    pass


def _own_commits(path: str, sha: str, forge: ForgeGit | None) -> list[str]:
    """*sha* less what any origin branch or the live default tip already holds: a merged-in default commit is not."""
    tip = (forge if forge is not None else ForgeGit(path)).default_tip().usable
    return [sha, "--not", *([tip] if tip else []), "--remotes=origin"]


def _default_branch_file(path: str, name: str) -> str:
    """*name* as the remote default branch holds it, so neither the pushed branch nor the working tree can relax it."""
    if not (branch := default_branch_or_empty(path)):
        return ""
    return git_run.run(repo=path, args=["show", f"refs/remotes/origin/{branch}:{name}"])


def _log_options(selection: list[str]) -> list[str]:
    return [*git_run.READ_FLAGS, EVERY_FILE_AS_TEXT, MERGE_DIFF, *selection]


def marked_files(path: str, selection: list[str]) -> list[str]:
    """Each file in which the commits of *selection* add a line carrying the inline allow marker."""
    patch = git_run.run_strict(repo=path, args=["log", "--patch", "--format=", *_log_options(selection)])
    return marked_paths(patch)


def _argv(log_opts: list[str], scratch: Path) -> list[str]:
    return [
        sys.executable,
        "-P",
        str(WRAPPER),
        "git",
        "--log-opts",
        " ".join(_log_options(log_opts)),
        "--config",
        str(scratch / CONFIG_NAME),
        "--gitleaks-ignore-path",
        str(scratch),
        "--redact",
        "--no-banner",
        "--log-level",
        "error",
        "--exit-code",
        str(FINDINGS_EXIT),
        "--report-format",
        "json",
        "--report-path",
        str(scratch / "report.json"),
        str(scratch),
    ]


def _scan(path: str, log_opts: list[str], scratch: Path) -> list[Finding]:
    # gitleaks reads the ignore file of the directory it scans, so git is reached by GIT_DIR.
    git_dir = git_run.run_strict(repo=path, args=["rev-parse", "--absolute-git-dir"])
    result = run_allowed_to_fail(
        _argv(log_opts, scratch),
        expected_codes=None,
        env=os.environ | {"GIT_DIR": git_dir},
        cwd=scratch,
        timeout=SCAN_TIMEOUT_SECONDS,
    )
    if result.returncode == 0 and ERROR_MARK not in result.stderr:
        return []
    if result.returncode != FINDINGS_EXIT:
        msg = f"gitleaks did not reach a verdict (exit {result.returncode})"
        raise ScanFailedError(msg)
    findings = json.loads((scratch / "report.json").read_text(encoding="utf-8"))
    if not isinstance(findings, list) or not findings or not all(isinstance(item, dict) for item in findings):
        msg = "gitleaks reported findings but its report lists none"
        raise ScanFailedError(msg)
    return cast("list[Finding]", findings)


def _findings(path: str, log_opts: list[str], *, config: str, ignore: str) -> list[Finding]:
    try:
        with tempfile.TemporaryDirectory(prefix="push-gitleaks-") as directory:
            scratch = Path(directory)
            (scratch / CONFIG_NAME).write_text(config, encoding="utf-8")
            (scratch / IGNORE_NAME).write_text(ignore + "\n", encoding="utf-8")
            findings = _scan(path, log_opts, scratch)
    except (OSError, TimeoutExpired, ValueError) as exc:
        msg = f"gitleaks could not scan the commits ({type(exc).__name__})"
        raise ScanFailedError(msg) from exc
    return findings


def credential_file(path: str, sha: str, *, forge: ForgeGit | None = None) -> str:
    """The first file gitleaks reports in the commits of *sha* no remote branch holds; ``""`` when it reports none.

    *forge* is the push's own, bound to its judged address; without one the checkout's ``origin`` is read.
    """
    selection = _own_commits(path, sha, forge)
    if not git_run.run_strict(repo=path, args=["rev-list", *selection]).split():
        return ""
    config = _default_branch_file(path, CONFIG_NAME) or STOCK_RULES
    findings = _findings(path, selection, config=config, ignore=_default_branch_file(path, IGNORE_NAME))
    return str(findings[0].get("File", "")) if findings else ""


def marked_file(path: str, sha: str, *, forge: ForgeGit | None = None) -> str:
    """The first file a line of the commits of *sha* no remote branch holds carries the allow marker in; else ``""``."""
    return next(iter(marked_files(path, _own_commits(path, sha, forge))), "")


def _is_commit(path: str, ref: str) -> bool:
    return git_run.run_with_status(repo=path, args=["rev-parse", "--verify", "-q", f"{ref}^{{commit}}"]).returncode == 0


def _selection(path: str, from_ref: str, to_sha: str) -> list[str]:
    return [f"{from_ref}..{to_sha}"] if _is_commit(path, from_ref) else [to_sha]


def pushed_range_findings(path: str, *, from_ref: str, to_sha: str) -> list[tuple[str, str]]:
    """``(rule, file)`` of each gitleaks finding from *from_ref* to *to_sha*, under the image's own rules."""
    selection = _selection(path, from_ref, to_sha)
    try:
        config = (IMAGE_TREE / CONFIG_NAME).read_text(encoding="utf-8")
        ignore = (IMAGE_TREE / IGNORE_NAME).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        msg = f"the image's gitleaks rules could not be read ({type(exc).__name__})"
        raise ScanFailedError(msg) from exc
    findings = _findings(path, selection, config=config, ignore=ignore)
    return sorted({(str(item.get("RuleID", "")), str(item.get("File", ""))) for item in findings})


def gate(env: Mapping[str, str], repo: str) -> tuple[int, str]:
    """The trusted push gate's exit status and its report, which names each rule and file and never a value."""
    from_ref, to_sha = env.get(FROM_REF_NAME, ""), env.get(TO_REF_NAME, "")
    if not from_ref or not to_sha:
        return REFUSED_STATUS, f"the pushed commits could not be scanned: {FROM_REF_NAME} or {TO_REF_NAME} is unset"
    try:
        findings = pushed_range_findings(repo, from_ref=from_ref, to_sha=to_sha)
        marked = marked_files(repo, _selection(repo, from_ref, to_sha))
    except (ScanFailedError, CommandFailedError) as exc:
        return REFUSED_STATUS, f"the pushed commits could not be scanned: {exc}"
    if not findings and not marked:
        return 0, ""
    lines = [f"gitleaks rule {rule} matches in {file}" for rule, file in findings]
    lines += [marker_refusal(file) for file in marked]
    lines.append(f"nothing was pushed: remove the value or the marker and commit again; {RULES_ROUTE}")
    return REFUSED_STATUS, "\n".join(lines)
