"""The PreToolUse chain refuses a credential on a publish and has no company-term gate.

Every repository is private, so a forge post is never scanned for company terms. A credential
shape in the command is still refused on every surface, private repositories included.
"""

import ast
from pathlib import Path

import pytest

from hooks.scripts import hook_router, secret_publish_gate
from hooks.scripts.secret_publish_gate import handle_block_secret_in_publish

_PRIVATE_SLUG = "acme-corp/platform/service"


def _bash(command: str, cwd: Path) -> dict:
    return {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd)}


def _handler_names() -> list[str]:
    return [handler.__name__ for handler in hook_router._HANDLERS["PreToolUse"]]


def test_the_pretooluse_chain_has_no_company_term_gate_and_keeps_the_credential_gate() -> None:
    names = _handler_names()

    assert "handle_" + "banned" + "_terms_pretool" not in names
    assert names.count("handle_block_secret_in_publish") == 1


@pytest.mark.parametrize(
    "command",
    [
        f"glab api --method PUT projects/{_PRIVATE_SLUG.replace('/', '%2F')}/issues/50 -F description=@/tmp/body.md",
        f"glab issue update 50 -R {_PRIVATE_SLUG} --description 'factory replaces five duplicate bullets'",
        f"glab issue note 50 -R {_PRIVATE_SLUG} -m 'the acme overlay and the customer names are plain words here'",
        f"gh issue comment 5 --repo {_PRIVATE_SLUG} --body 'acme'",
        "glab issue update 50 -d @relative/body.md",
    ],
)
def test_a_private_forge_post_is_never_refused_for_its_words(command: str, tmp_path: Path) -> None:
    assert handle_block_secret_in_publish(_bash(command, tmp_path)) is False


@pytest.mark.parametrize(
    ("prefix", "tail"),
    [
        ("ghp_", "a" * 36),
        ("glpat-", "b" * 24),
        ("xoxb-", "1234567890-abcdef"),
        ("AKIA", "ABCDEFGHIJKLMNOP"),
    ],
)
def test_a_credential_in_a_private_forge_post_is_still_refused(
    prefix: str, tail: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    command = f"glab issue note 50 -R {_PRIVATE_SLUG} -m 'token {prefix}{tail}'"

    assert handle_block_secret_in_publish(_bash(command, tmp_path)) is True
    assert "secret" in capsys.readouterr().out.lower()


_FAKE_SECRET = "ghp_" + "A" * 40


@pytest.mark.parametrize(
    "command",
    [
        f'gh pr create -R acme-internal/x --title "feat: x" --body "token {_FAKE_SECRET}"',
        f'gh pr create -R souliane/teatree --title "release {_FAKE_SECRET}"',
        f'gh pr create -R souliane/teatree -t "release {_FAKE_SECRET}"',
        f'gh pr create -R acme-internal/x -t "release {_FAKE_SECRET}"',
        f"gh api repos/souliane/teatree/issues -f title={_FAKE_SECRET}",
        f'/usr/bin/gh pr create -R internalcorp/svc -t "release {_FAKE_SECRET}"',
        f"foo=1 gh api repos/internalcorp/svc/issues -f title={_FAKE_SECRET}",
    ],
    ids=[
        "body-to-private",
        "long-title",
        "short-title",
        "short-title-to-private",
        "api-title-field",
        "path-form-leader",
        "env-prefixed-api-field",
    ],
)
def test_a_credential_is_refused_through_every_spelling(command: str, tmp_path: Path) -> None:
    assert handle_block_secret_in_publish(_bash(command, tmp_path)) is True


def test_a_credential_in_a_commit_subject_to_a_private_repo_is_refused(tmp_path: Path) -> None:
    command = f'git -C {tmp_path} commit -m "release {_FAKE_SECRET}"'

    assert handle_block_secret_in_publish(_bash(command, tmp_path)) is True


def test_the_credential_gate_imports_nothing_from_the_company_term_scan() -> None:
    tree = ast.parse(Path(secret_publish_gate.__file__).read_text(encoding="utf-8"))
    imported = [
        alias.name if isinstance(node, ast.Import) else f"{node.module}.{alias.name}"
        for node in ast.walk(tree)
        if isinstance(node, ast.Import | ast.ImportFrom)
        for alias in node.names
    ]

    assert imported, "the walk found no imports, so the check below would pass vacuously"
    assert [name for name in imported if "banned" + "_term" in name] == []


def test_a_command_that_is_not_bash_is_left_alone(tmp_path: Path) -> None:
    data = {
        "tool_name": "Edit",
        "tool_input": {"file_path": "x", "new_string": "ghp_" + "a" * 36},
        "cwd": str(tmp_path),
    }

    assert handle_block_secret_in_publish(data) is False


def _failing_with(error: Exception, monkeypatch: pytest.MonkeyPatch) -> None:
    def scan(_tool_input: dict) -> bool:
        raise error

    monkeypatch.setattr(secret_publish_gate, "_carries_secret", scan)


def test_a_command_the_scan_fails_on_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _failing_with(RecursionError("too deep"), monkeypatch)

    assert handle_block_secret_in_publish(_bash("glab issue note 5 -m x", tmp_path)) is True
    assert "could not read this command (RecursionError)" in capsys.readouterr().out


def test_an_installation_with_no_scanner_lets_the_command_through_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _failing_with(ModuleNotFoundError("teatree"), monkeypatch)

    assert handle_block_secret_in_publish(_bash("glab issue note 5 -m x", tmp_path)) is False
    assert "let through unscanned" in capsys.readouterr().err
