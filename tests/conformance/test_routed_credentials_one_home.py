"""A credential a venue can route to another entry is read through ``teatree.seam_default.credentials``, never by its default."""

import ast
from pathlib import Path

from teatree.forge_identity import entries
from teatree.seam_default import overlay_settings
from teatree.seam_default.config import DefaultOverlayConfig
from teatree.secret_store import secret_registry
from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = SRC / "teatree" / "seam_default" / "credentials.py"
_RAW_READERS = frozenset(
    {"read_pass", "read_pass_required", "pass_or_default", "pass_required", "read_entry", "confirmed_read"}
)


def _routed_entries() -> frozenset[str]:
    config = DefaultOverlayConfig()
    return frozenset(config.secret_pass_key(credential) for credential in config.declared_credentials())


def _names_of_routed_entries(routed: frozenset[str]) -> dict[str, str]:
    named = {
        name: value
        for module in (overlay_settings, entries)
        for name, value in vars(module).items()
        if name.isupper() and isinstance(value, str)
    }
    named |= {name: value.label for name, value in vars(secret_registry).items() if value in secret_registry.REGISTRY}
    return {name: value for name, value in named.items() if value in routed}


def _routed_entry(node: ast.expr, routed: frozenset[str], named: dict[str, str]) -> str | None:
    if isinstance(node, ast.Constant) and node.value in routed:
        return node.value
    if isinstance(node, ast.Name):
        return named.get(node.id)
    if isinstance(node, ast.Attribute):
        if node.attr == "label":
            return _routed_entry(node.value, routed, named)
        return named.get(node.attr)
    return None


def _called_name(node: ast.expr) -> str:
    return node.id if isinstance(node, ast.Name) else getattr(node, "attr", "")


def _raw_reads(source: str, routed: frozenset[str], named: dict[str, str]) -> list[str]:
    reads = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        args = [*node.args, *(keyword.value for keyword in node.keywords)]
        function = _called_name(node.func)
        if function == "partial" and node.args:
            function, args = _called_name(node.args[0]), args[1:]
        if function not in _RAW_READERS:
            continue
        reads += [f"{node.lineno}: {entry}" for arg in args if (entry := _routed_entry(arg, routed, named))]
    return reads


def _readers_outside_the_home() -> dict[str, list[str]]:
    routed = _routed_entries()
    named = _names_of_routed_entries(routed)
    return {
        path.relative_to(SRC).as_posix(): reads
        for path in python_files(SRC)
        if path != HOME and "migrations" not in path.parts
        if (reads := _raw_reads(path.read_text(encoding="utf-8"), routed, named))
    }


def test_no_module_outside_the_home_reads_a_routed_credential_by_its_default_entry() -> None:
    assert _readers_outside_the_home() == {}


def test_the_check_sees_every_spelling_of_a_direct_read() -> None:
    routed = _routed_entries()
    named = _names_of_routed_entries(routed)
    reads = (
        "read_pass(PAT_ENTRY)",
        "confirmed_read(read_pass, PAT_ENTRY)",
        "confirmed_read(partial(read_pass, PAT_ENTRY))",
        "read_pass(key=PAT_ENTRY)",
        "secrets.read_pass(entries.PAT_ENTRY)",
        "pass_or_default(overlay_settings.GITLAB_TOKEN_PASS_KEY)",
        "read_pass_required(secret_registry.NOTION.label)",
        'read_entry("dev/psql")',
    )

    assert [read for read in reads if not _raw_reads(read, routed, named)] == []
    assert _raw_reads("pass_or_default(secret_registry.E2E_LOGIN.label)", routed, named) == []
