"""A GitLab credential is the factory's or a person's own: no other kind is named anywhere in the code."""

import ast
import inspect
import re
from pathlib import Path

from teatree.forge_identity import Kind
from teatree.forge_identity.entries import user_entry

SRC = Path(__file__).resolve().parents[2] / "src"
OTHER_KIND = re.compile(
    r"(?<!cache_)(?<!cold_)(read|write)_tokens\b|read_token_\w|(?<!cache_)(?<!cold_)write_token\b|(READ|WRITE)_TOKENS?\b"
    r"|[Pp]roject_?[Tt]oken|PROJECT_TOKEN|forge_read_token|FORGE_READ_(SETTING|NAME)"
)


def _names(tree: ast.AST) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(tree):
        match node:
            case ast.Name(id=name) | ast.Attribute(attr=name) | ast.arg(arg=name) | ast.alias(name=name):
                found.add(name)
            case ast.FunctionDef(name=name) | ast.ClassDef(name=name):
                found.add(name)
            case ast.Constant(value=str() as text):
                found.add(text)
    return found


def _may_name_a_gitlab_credential(path: Path) -> bool:
    # The GitHub App's installation tokens and the record of retired setting keys name no GitLab credential.
    relative = path.relative_to(SRC).as_posix()
    return "migrations" not in path.parts and "/github" not in relative and not relative.endswith("known_settings.py")


def test_no_module_names_a_third_gitlab_credential_kind() -> None:
    named = sorted(
        f"{path.relative_to(SRC)}: {name}"
        for path in SRC.rglob("*.py")
        if _may_name_a_gitlab_credential(path)
        for name in _names(ast.parse(path.read_text(encoding="utf-8")))
        if OTHER_KIND.search(name) and "github" not in name
    )

    assert named == []


def test_the_identity_kinds_are_the_factory_a_person_and_the_tenant_test_login() -> None:
    assert {kind.name for kind in Kind} == {"BOT_ACCOUNT", "USER_FALLBACK", "TEST_LOGIN"}


def test_a_person_holds_one_gitlab_token() -> None:
    assert list(inspect.signature(user_entry).parameters) == ["account", "forge"]
    assert user_entry("alice") == "gitlab/user/alice/token"
