"""A failed Secret Manager read is named by the one table of its answers, which the probe also reads."""

import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from teatree.forge_writer.secret_fetch import (
    INVALID,
    NO_CREDENTIAL,
    NOT_FOUND,
    PERMISSION_DENIED,
    UNAVAILABLE,
    SecretUnreadableError,
    fetch_secret,
)
from tests._factory_owned import SRC_ROOT, instance_sources

_STATUS_WORDS = ("PERMISSION_DENIED", "NOT_FOUND", "FAILED_PRECONDITION", "INVALID_ARGUMENT", "UNAUTHENTICATED")


def _refused_with(stderr: str) -> str:
    refused_read = SimpleNamespace(returncode=1, stdout="", stderr=stderr)
    with (
        patch("teatree.forge_writer.secret_fetch.mounted_payload", return_value=None),
        patch("teatree.forge_writer.secret_fetch.run_bounded_group", return_value=refused_read),
        pytest.raises(SecretUnreadableError) as refused,
    ):
        fetch_secret("a-secret")
    return refused.value.error_class


@pytest.mark.parametrize(
    ("stderr", "error_class"),
    [
        ("ERROR: PERMISSION_DENIED: Permission 'secretmanager.versions.access' denied", PERMISSION_DENIED),
        ("ERROR: NOT_FOUND: Secret [projects/1/secrets/x] not found", NOT_FOUND),
        ("ERROR: FAILED_PRECONDITION: Secret Version [3] is in DISABLED state", INVALID),
        ("ERROR: INVALID_ARGUMENT: the secret id is malformed", INVALID),
        ("ERROR: UNAUTHENTICATED: the request does not have valid authentication credentials", NO_CREDENTIAL),
        ("ERROR: You do not currently have an active account selected.", NO_CREDENTIAL),
        ("ERROR: something nobody has seen before", UNAVAILABLE),
    ],
)
def test_each_answer_of_secret_manager_is_named_by_its_class(stderr: str, error_class: str) -> None:
    assert _refused_with(stderr) == error_class


def _spelling(paths: list[Path], root: Path) -> set[str]:
    return {
        str(path.relative_to(root))
        for path in paths
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and any(w in node.value for w in _STATUS_WORDS)
    }


def test_only_the_fetch_module_spells_the_status_words_secret_manager_answers_with() -> None:
    assert _spelling(instance_sources(), SRC_ROOT) == {"forge_writer/secret_fetch.py"}


def test_the_scan_sees_a_second_classifier(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text('ANSWERED = re.compile(r"FAILED_PRECONDITION")\n', encoding="utf-8")

    assert _spelling(list(tmp_path.glob("*.py")), tmp_path) == {"second.py"}
