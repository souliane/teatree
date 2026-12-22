"""The scanner, the keystone's merge step and the identity module import no token resolver; one module names the pool."""

import ast

import pytest

from tests._factory_owned import SRC_ROOT, instance_sources

SRC = SRC_ROOT
_ACTING_AS_THE_OWNER = (
    "merge_gates/own_mr_merge.py",
    "merge_gates/keystone_merge.py",
    "approvals/operator_identity.py",
    "approvals/owner_receipts.py",
)
_TOKEN_RESOLVER_MODULES = (
    "teatree.forge_credentials",
    "teatree.utils.secrets",
    "teatree.seam_default.credentials",
    "teatree.forge_identity.sources",
    "teatree.forge_writer.secret_fetch",
    "teatree.forge_writer.user_fallback",
    "teatree.forge_writer.tokens",
)
_TOKEN_RESOLVER_NAMES = frozenset(
    {"bound_merge_token", "read_pass", "resolve_named_overlay_token", "resolve_slug_token", "resolve_url_token"}
)


def _is_resolver_module(name: str) -> bool:
    return any(name == module or name.startswith(f"{module}.") for module in _TOKEN_RESOLVER_MODULES)


def token_resolver_imports(source: str) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.module:
            if _is_resolver_module(node.module):
                found.add(node.module)
            found |= {alias.name for alias in node.names if alias.name in _TOKEN_RESOLVER_NAMES}
        elif isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names if _is_resolver_module(alias.name)}
    return found


def test_the_check_names_every_way_a_module_can_import_a_token_resolver() -> None:
    source = (
        "import teatree.utils.secrets\n"
        "from teatree.forge_credentials import ForgeTokenState\n"
        "from teatree.core.merge.bound_token import bound_merge_token\n"
    )

    assert token_resolver_imports(source) == {"teatree.utils.secrets", "teatree.forge_credentials", "bound_merge_token"}


@pytest.mark.parametrize("module", _ACTING_AS_THE_OWNER)
def test_a_module_that_acts_as_the_owner_imports_no_token_resolver(module: str) -> None:
    assert token_resolver_imports((SRC / module).read_text(encoding="utf-8")) == set()


def test_only_the_writers_secret_names_spell_the_owner_pools_setting() -> None:
    spellers = {
        path for path in instance_sources() if "FACTORY_GITLAB_OWNER_POOL_SECRET" in path.read_text(encoding="utf-8")
    }

    assert spellers == {SRC / "forge_writer" / "secret_names.py"}
