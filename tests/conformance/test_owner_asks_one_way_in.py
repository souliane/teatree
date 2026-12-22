"""The owner's words have one way in and none out: a second digest, a text column or a new text reader fails here."""

import ast
import inspect
import re
from pathlib import Path

from teatree.hooks import verbatim_paste
from teatree.ops.management.commands.asks import Command as AsksCommand
from teatree.ops.models.owner_ask import OwnerAskVersion
from teatree.ops.models.owner_ask_message import OwnerAskMessage
from teatree.owner_asks import owner_ask_pointer as pointer
from teatree.owner_asks import snapshot
from teatree.owner_asks.owner_ask_pointer import SNAPSHOT_FILENAME, fingerprint_of
from tests._factory_owned import SRC_ROOT, instance_sources
from tests.conformance._src_tree import python_files

PACKAGE = SRC_ROOT
ROOT = PACKAGE.parents[1]
LEDGER_SOURCES = sorted(
    [
        *(PACKAGE / "owner_asks").glob("*.py"),
        *(PACKAGE / "ops" / "models").glob("owner_ask*.py"),
        PACKAGE / "ops" / "management" / "commands" / "asks.py",
    ]
)
MAY_HASH = {"owner_ask_pointer.py", "verify.py"}
FILE_COMMAND_SHAPE = re.compile(r'teatree asks|asks file|--summary "|--not-an-ask "|--card <')
MAY_READ_A_TEXT_ATTRIBUTE = {
    ("ops/models/owner_ask.py", "self.text"),
    ("ops/models/owner_ask_message.py", "row.text"),
    ("ops/models/owner_ask_confirmation.py", "version.text"),
    ("ops/management/commands/asks.py", "row.text"),
    ("owner_asks/cards.py", "reply.text"),
}


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def _string_literals_outside_docstrings(tree: ast.Module) -> list[str]:
    documented = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    docstrings = {
        id(first.value)
        for owner in ast.walk(tree)
        if isinstance(owner, documented)
        and owner.body
        and isinstance(first := owner.body[0], ast.Expr)
        and isinstance(first.value, ast.Constant)
        and isinstance(first.value.value, str)
    }
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings
    ]


def test_a_message_has_no_text_column_and_capture_takes_no_text() -> None:
    assert "text" not in {field.name for field in OwnerAskMessage._meta.get_fields()}
    assert {"text_sha256", "source_ref", "summary"} <= {field.name for field in OwnerAskMessage._meta.get_fields()}
    parameters = inspect.signature(OwnerAskMessage.objects.capture).parameters
    assert "text" not in parameters
    assert "fingerprint" in parameters


def test_a_version_the_owner_wrote_keeps_a_summary_and_a_link_to_the_message_not_text() -> None:
    names = {field.name for field in OwnerAskVersion._meta.get_fields()}
    assert {"summary", "message", "text_sha256"} <= names
    assert "owner_ask_owner_version_holds_no_words" in {c.name for c in OwnerAskVersion._meta.constraints}


def test_only_the_pointer_module_hashes_words() -> None:
    hashing = {
        path.name
        for path in LEDGER_SOURCES
        if any(
            isinstance(node, ast.Import | ast.ImportFrom) and "hashlib" in ast.unparse(node)
            for node in ast.walk(_tree(path))
        )
    }
    assert hashing <= MAY_HASH


def test_the_one_function_that_shingles_and_hashes_is_the_core_one() -> None:
    words = "this is a sample request sentence about the weekly order report and the colours of the parcel labels"

    assert fingerprint_of(words).shingle_digests == tuple(sorted(verbatim_paste.shingle_digests(words)))
    defined = {
        (path.relative_to(ROOT).as_posix(), node.name)
        for path in [
            *instance_sources(),
            *(ROOT / "scripts").rglob("owner_ask_*.py"),
        ]
        for node in ast.walk(_tree(path))
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and "shingle" in node.name.lower()
    }
    assert defined == set()


def test_a_digest_is_never_cut_to_a_hand_spelled_length() -> None:
    surfaces = [
        *LEDGER_SOURCES,
        *(ROOT / "scripts" / "hooks").glob("owner_ask_*.py"),
        ROOT / "tests" / "_owner_ask_kit.py",
    ]
    hand_spelled = {
        (path.relative_to(ROOT).as_posix(), ast.unparse(node))
        for path in surfaces
        for node in ast.walk(_tree(path))
        if isinstance(node, ast.Subscript)
        and isinstance(node.slice, ast.Slice)
        and isinstance(node.slice.upper, ast.Constant)
        and re.search(r"sha256|digest", ast.unparse(node.value), re.IGNORECASE)
    }
    assert hand_spelled == set()
    assert snapshot.path().name == SNAPSHOT_FILENAME


def test_the_file_command_is_spelled_once_for_the_mac_hooks() -> None:
    surfaces = [*python_files(ROOT / "src"), *(ROOT / "scripts" / "hooks").glob("owner_ask_*.py")]
    spelled = {
        path.relative_to(ROOT).as_posix()
        for path in surfaces
        for text in _string_literals_outside_docstrings(_tree(path))
        if FILE_COMMAND_SHAPE.search(text)
    }
    assert spelled == {"src/teatree/owner_asks/owner_ask_pointer.py"}


def test_the_file_command_names_exactly_the_options_asks_file_takes() -> None:
    taken = {
        f"--{name.replace('_', '-')}"
        for name in inspect.signature(AsksCommand.file).parameters
        if name not in {"self", "message_id"}
    }
    assert set(re.findall(r"--[a-z-]+", pointer.file_command(1))) == taken


def test_only_the_known_places_read_a_text_attribute() -> None:
    reads = {
        (path.relative_to(PACKAGE).as_posix(), ast.unparse(node))
        for path in LEDGER_SOURCES
        for node in ast.walk(_tree(path))
        if isinstance(node, ast.Attribute) and node.attr == "text"
    }
    assert reads == MAY_READ_A_TEXT_ATTRIBUTE
