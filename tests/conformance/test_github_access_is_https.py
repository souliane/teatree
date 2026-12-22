"""GitHub is reached over HTTPS with a token credential, never SSH.

An ``origin`` set to an ssh URL in a provisioning path, or a ``url`` … ``insteadOf`` rewrite pointing github.com at
one, would make key distribution a hidden dependency no token credential can serve.

The scan is narrow, because the tree PARSES ssh remotes on purpose for arbitrary third-party repositories: only a
MUTATING shape counts (an ssh GitHub URL within three lines of a ``git clone`` / ``remote add`` / ``remote set-url`` /
``remote.origin.url``, or an ``insteadOf`` being ASSIGNED). ``tests/`` is not scanned: its ssh-form remotes are
fixtures. A documentation line that must show the forbidden form carries an inline ``github-ssh:allow`` marker.
"""

import re
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]

_SCAN_DIRS = ("agents", "deploy", "dev", "docs", "hooks", "scripts", "skills", "src/teatree")
_SCAN_FILES = ("AGENTS.md", "docs/BLUEPRINT.md", "CLAUDE.md", "README.md")
_SKIP_DIRS = frozenset({".git", ".venv", "__pycache__", "node_modules"})
_SKIP_SUFFIXES = frozenset({".gif", ".ico", ".jpeg", ".jpg", ".pdf", ".png", ".svg", ".woff", ".woff2"})

_ALLOW_MARKER = "github-ssh:allow"

#: An ssh-form GitHub remote, including the ``github.com-<alias>`` ssh Host alias form.
_SSH_GITHUB_RE = re.compile(r"(?:ssh://)?git@github\.com(?:-[\w.-]+)?[:/]", re.IGNORECASE)
_GITHUB_RE = re.compile(r"github\.com", re.IGNORECASE)

#: Shapes that SET a remote: shell, an argv list and the raw config key. A parser matches none of them.
_MUTATING_RE = re.compile(
    r"""git\s+clone
        | ["']clone["']
        | remote["'\s,]+(?:add|set-url)
        | remote\.origin\.(?:url|pushurl)
    """,
    re.IGNORECASE | re.VERBOSE,
)

#: An ``insteadOf`` being ASSIGNED; prose naming ``insteadOf`` is not a rewrite.
_INSTEAD_OF_SET_RE = re.compile(
    r"""git["'\s,]+config[^\n]*insteadof
        | ^[^\S\n]*\[\s*url[\s"']
        | insteadof["'\s]*=
    """,
    re.IGNORECASE | re.VERBOSE | re.MULTILINE,
)

#: How far back a mutating verb may sit from the URL it acts on: a wrapped argv list, not two statements.
_WINDOW = 3


def violations(label: str, text: str) -> list[str]:
    lines = text.splitlines()
    found: list[str] = []
    for index, line in enumerate(lines):
        if _ALLOW_MARKER in line:
            continue
        window = "\n".join(lines[max(0, index - _WINDOW + 1) : index + 1])
        if _SSH_GITHUB_RE.search(line) and _MUTATING_RE.search(window):
            found.append(f"{label}:{index + 1}: sets an ssh GitHub remote — {line.strip()}")
        elif _INSTEAD_OF_SET_RE.search(line) and _GITHUB_RE.search(window):
            found.append(f"{label}:{index + 1}: configures an insteadOf rewrite for github.com — {line.strip()}")
    return found


def _scanned_files() -> list[Path]:
    paths = [_REPO_ROOT / name for name in _SCAN_FILES]
    for directory in _SCAN_DIRS:
        for path in sorted((_REPO_ROOT / directory).rglob("*")):
            if not path.is_file() or path.suffix.lower() in _SKIP_SUFFIXES:
                continue
            if _SKIP_DIRS.intersection(path.relative_to(_REPO_ROOT).parts):
                continue
            paths.append(path)
    return paths


def test_no_provisioning_path_sets_an_ssh_github_remote() -> None:
    found: list[str] = []
    for path in _scanned_files():
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        found.extend(violations(str(path.relative_to(_REPO_ROOT)), text))

    assert len(_scanned_files()) > 500
    assert not found, "GitHub is reached over HTTPS with a token credential, never SSH:\n" + "\n".join(found)


@pytest.mark.parametrize(
    "text",
    [
        "git clone git@github.com:owner/repo.git ~/workspace/repo",
        'git remote set-url origin "git@github.com:owner/repo.git"',
        'run_git(\n    clone, "remote", "add", "origin",\n    "git@github.com:owner/repo.git",\n)',
        "git clone ssh://git@github.com:22/owner/repo.git",
        "git remote set-url origin git@github.com-work:owner/repo.git",
        'git config --global url."git@github.com:".insteadOf https://github.com/',  # privacy-scan:allow
        '[url "git@github.com:"]\n\tinsteadOf = https://github.com/\n',  # privacy-scan:allow
        'run(["git", "config", "remote.origin.url", "git@github.com:owner/repo.git"])',
    ],
)
def test_the_scanner_goes_red_on_a_real_violation(text: str) -> None:
    assert violations("x", text)


@pytest.mark.parametrize(
    "text",
    [
        'for prefix in ("git@github.com:", "ssh://git@github.com/"):',  # privacy-scan:allow
        'url="${url#ssh://git@github.com/}"\nurl="${url#git@github.com:}"',  # privacy-scan:allow
        "Never point `origin` at `git@github.com:owner/repo`; the `insteadOf` rewrite is banned too.",
        "git remote set-url origin git@gitlab.com:owner/repo.git",
        "git clone https://github.com/owner/repo.git ~/workspace/repo",
        f"git clone git@github.com:owner/repo.git   # {_ALLOW_MARKER} doc example",
    ],
)
def test_the_scanner_leaves_parsers_gitlab_https_and_marked_lines_alone(text: str) -> None:
    assert violations("x", text) == []
