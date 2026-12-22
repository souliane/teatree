"""The factory bot's token is read through the settings resolver, so a venue's alias row works everywhere."""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
_NAMES = frozenset({"GITLAB_FACTORY_BOT_TOKEN_PASS_KEY", "FACTORY_BOT_ENTRY"})
_LITERALS = frozenset({"gitlab_factory_bot_token", "gitlab_factory_bot_token_pass_key", "gitlab/pat-factory-bot"})

#: The module that names the entry, the one that registers its default, the secret table that describes the label
#: (it reads no value), the resolver, and the overlay's own read.
_HOMES = frozenset(
    {
        "forge_identity/entries.py",
        "seam_default/overlay_settings.py",
        "secret_store/secret_registry.py",
        "seam_default/credentials.py",
        "seam_default/config.py",
    }
)


def _spells_the_bot_token(source: str) -> bool:
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Name) and node.id in _NAMES:
            return True
        if isinstance(node, ast.Attribute) and node.attr in _NAMES:
            return True
        if isinstance(node, ast.Constant) and node.value in _LITERALS:
            return True
    return False


def _spellers(root: Path) -> set[str]:
    return {
        path.relative_to(root).as_posix()
        for path in root.rglob("*.py")
        if _spells_the_bot_token(path.read_text(encoding="utf-8"))
    }


def test_only_the_resolver_and_its_homes_spell_the_bot_token_entry() -> None:
    assert _spellers(SRC) == _HOMES


def test_the_check_sees_a_direct_read_of_the_entry() -> None:
    reads = (
        "read_pass(overlay_settings.GITLAB_FACTORY_BOT_TOKEN_PASS_KEY)",
        "read_pass(FACTORY_BOT_ENTRY)",
        'resolve_named_overlay_token(FACTORY_OVERLAY, credential="gitlab_factory_bot_token")',
        'read_pass("gitlab/pat-factory-bot")',
    )

    assert all(_spells_the_bot_token(read) for read in reads)
    assert not _spells_the_bot_token("read_pass(overlay_settings.GITLAB_TOKEN_PASS_KEY)")
