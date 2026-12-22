# test-path: cross-cutting — reads every config, hook and workflow; deploy_layout only names the Dockerfiles.
"""Every repo path the image Dockerfiles, the pre-commit configs, the plugin hooks and the workflows name still exists.

A deletion that leaves one of these pointing at nothing fails only where it is read: a COPY of a gone directory
breaks only the image build, a hook entry naming a gone script blocks a later commit, a plugin hook naming a
gone script errors in every session, and a workflow step naming a gone script reds CI on the next push.
"""

import json
import re
import subprocess
from pathlib import Path

import yaml

from teatree.deploy_layout import IMAGE_DOCKERFILES
from teatree.llm.claude_settings_template import TREE_ROOT_TOKEN
from tests._ci_workflows import (
    CI_WORKFLOW,
    REPO_ROOT,
    dockerfile_copy_sources,
    path_matches,
    tracked_files,
    workflow_paths,
)

_REPO_TREES = "scripts|ci|dev|deploy|hooks|src|docs|evals|e2e|tests|skills|agents"
_PATH_TOKEN = re.compile(rf"(?<![\w$/.@-])((?:{_REPO_TREES})/[\w./*?{{}},@-]*[\w*}}])")
_PLUGIN_ROOT = f"{TREE_ROOT_TOKEN}/"
_HOOK_DOCUMENTS = ("hooks/factory-hooks.json",)

SECRET_SCAN_FILES = (
    "scripts/hooks/gitleaks.py",
    ".gitleaks.toml",
    ".gitleaksignore",
    "hooks/scripts/credential_redaction.py",
    "tests/test_gitleaks_pinned_install.py",
    "tests/scripts/test_gitleaks_hook.py",
    "tests/scripts/test_secret_scan_catches_a_fresh_credential.py",
    "tests/teatree_loop/test_substrate_pinger_gitleaks_shape.py",
)


def _resolves(reference: str, files: list[str], directories: set[str]) -> bool:
    reference = reference.rstrip("/")
    if any(mark in reference for mark in "*?{"):
        return any(path_matches(reference, path) for path in files)
    return reference in directories or reference in files


def _tokens(text: str) -> list[str]:
    found = _PATH_TOKEN.findall(text)
    return [part for token in found for part in ([token] if "{" in token else token.split(","))]


def named_paths(repo: Path) -> list[tuple[str, str]]:
    """Every (where, reference) pair a repo path is named by; a glob is a reference that must match a tracked file."""
    named: list[tuple[str, str]] = []
    for config in sorted(repo.glob(".pre-commit-config*.yaml")):
        for hooks in yaml.safe_load(config.read_text(encoding="utf-8"))["repos"]:
            if hooks["repo"] != "local":
                continue
            for hook in hooks["hooks"]:
                where = f"{config.name} {hook['id']}"
                command = " ".join([hook.get("entry", ""), *map(str, hook.get("args", []))])
                named += [(where, token) for token in _tokens(command)]
    for document in _HOOK_DOCUMENTS:
        if (repo / document).is_file():
            text = (repo / document).read_text(encoding="utf-8")
            named += [(document, token) for token in _tokens(text.replace(_PLUGIN_ROOT, " "))]
    for workflow in workflow_paths(repo):
        named += [(str(workflow), token) for token in _tokens((repo / workflow).read_text(encoding="utf-8"))]
    return named


def files_patterns(repo: Path) -> list[tuple[str, str]]:
    """Every pre-commit `files:` regex, which selects nothing once the files it was written for are gone."""
    patterns: list[tuple[str, str]] = []
    for config in sorted(repo.glob(".pre-commit-config*.yaml")):
        for hooks in yaml.safe_load(config.read_text(encoding="utf-8"))["repos"]:
            patterns += [(f"{config.name} {hook['id']}", hook["files"]) for hook in hooks["hooks"] if "files" in hook]
    return patterns


def image_copy_paths(repo: Path) -> list[tuple[str, str]]:
    return [("Dockerfile COPY", source) for source in dockerfile_copy_sources(repo)]


def _unresolved(repo: Path, named: list[tuple[str, str]]) -> list[str]:
    files = tracked_files(repo)
    directories = {"/".join(path.split("/")[:depth]) for path in files for depth in range(1, path.count("/") + 1)}
    return [f"{where}: {reference}" for where, reference in named if not _resolves(reference, files, directories)]


def dangling(repo: Path) -> list[str]:
    files = tracked_files(repo)
    unresolved = _unresolved(repo, named_paths(repo))
    unresolved += [
        f"{where} files: {pattern}"
        for where, pattern in files_patterns(repo)
        if not any(re.search(pattern, path) for path in files)
    ]
    return sorted(set(unresolved))


def test_every_path_the_repo_names_exists() -> None:
    assert dangling(REPO_ROOT) == []


def test_every_path_the_image_dockerfiles_copy_exists() -> None:
    assert sorted(set(_unresolved(REPO_ROOT, image_copy_paths(REPO_ROOT)))) == []


def test_the_scan_reads_every_kind_of_reference_it_guards() -> None:
    sources = {where.split()[0] for where, _ in named_paths(REPO_ROOT)}

    assert {".pre-commit-config.yaml", *_HOOK_DOCUMENTS, str(CI_WORKFLOW)} <= sources
    assert len(named_paths(REPO_ROOT)) > 55
    assert len(files_patterns(REPO_ROOT)) > 2


def test_the_secret_scan_files_are_all_kept() -> None:
    assert [path for path in SECRET_SCAN_FILES if path not in tracked_files()] == []


def _write(repo: Path, relative: str, text: str) -> None:
    (repo / relative).parent.mkdir(parents=True, exist_ok=True)
    (repo / relative).write_text(text, encoding="utf-8")


def test_a_reference_to_a_deleted_path_is_named_where_it_is_made(tmp_path: Path) -> None:
    _write(tmp_path, "scripts/hooks/kept.sh", "")
    _write(tmp_path, "hooks/scripts/kept.sh", "")
    for name in IMAGE_DOCKERFILES:
        _write(tmp_path, name, "FROM scratch\nCOPY scripts/ /src/scripts/\nCOPY gone/ /src/gone/\n")
    _write(
        tmp_path,
        ".pre-commit-config.yaml",
        yaml.safe_dump(
            {
                "repos": [
                    {
                        "repo": "local",
                        "hooks": [
                            {"id": "kept", "entry": "scripts/hooks/kept.sh", "files": "^scripts/"},
                            {"id": "gone", "entry": "bash scripts/hooks/gone.sh", "files": "^overlay/"},
                        ],
                    }
                ]
            }
        ),
    )
    _write(
        tmp_path,
        "hooks/factory-hooks.json",
        json.dumps(
            {"hooks": [{"command": f"{_PLUGIN_ROOT}hooks/scripts/kept.sh {_PLUGIN_ROOT}hooks/scripts/gone.sh"}]}
        ),
    )
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "--all"], cwd=tmp_path, check=True)

    assert dangling(tmp_path) == [
        ".pre-commit-config.yaml gone files: ^overlay/",
        ".pre-commit-config.yaml gone: scripts/hooks/gone.sh",
        "hooks/factory-hooks.json: hooks/scripts/gone.sh",
    ]
    assert sorted(set(_unresolved(tmp_path, image_copy_paths(tmp_path)))) == ["Dockerfile COPY: gone/"]
