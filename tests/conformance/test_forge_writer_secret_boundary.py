"""Only the writer's views reach the bot-token store, and only one module spells the bot secret's setting."""

import re
from pathlib import Path

from teatree.deploy_layout import DEPLOY_DIR
from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src"
WRITER = SRC / "teatree" / "forge_writer"
_TOKENS_IMPORT = re.compile(
    r"^\s*(?:from\s+teatree\.forge_writer\.tokens\s+import|import\s+teatree\.forge_writer\.tokens"
    r"|from\s+teatree\.forge_writer\s+import\s+[^\n]*\btokens\b|from\s+\.\s*tokens\s+import|from\s+\.\s+import\s+[^\n]*\btokens\b)",
    re.MULTILINE,
)


def _python_files() -> list[Path]:
    return python_files(SRC)


def test_only_the_writers_views_import_the_token_store() -> None:
    importers = {path for path in _python_files() if _TOKENS_IMPORT.search(path.read_text(encoding="utf-8"))}

    assert importers == {WRITER / "views.py"}


def test_only_one_module_spells_the_bot_secrets_setting() -> None:
    spellers = {path for path in _python_files() if "FACTORY_GITLAB_SECRET" in path.read_text(encoding="utf-8")}

    assert spellers == {WRITER / "secret_names.py"}


def test_the_per_project_write_token_map_is_gone_from_the_code_and_the_deploy_files() -> None:
    gone = re.compile(r"gitlab-write-tokens|GITLAB_WRITE_TOKENS|WriteTokenStore|\bwrite_tokens\b")
    deploy = SRC.parent / DEPLOY_DIR
    found = {
        path
        for root in (SRC, deploy)
        for path in root.rglob("*")
        if path.is_file() and path.suffix in {".py", ".sh", ".yml", ".md"} and gone.search(path.read_text("utf-8"))
    }

    assert found == set()


def test_no_module_outside_the_writer_package_imports_the_secret_names() -> None:
    importers = {
        path
        for path in _python_files()
        if "forge_writer.secret_names" in path.read_text(encoding="utf-8") and WRITER not in path.parents
    }

    assert importers == set()
