"""The HTTPS caller is proven through ``mcp/signed_token.py`` alone and only ``mcp/http_transport.py`` builds the app.

Each sign-in mode reads its own header in its own module; one function, ``OperatorIdentity.objects.signed_in``, called
from ``mcp/sign_in.py`` alone, decides who a signed-in email is.
"""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, src_modules

_HOMES = {
    "mcp/signed_token.py": frozenset({"jwt.decode", "get_unverified_header", "PyJWK"}),
    "mcp/iap.py": frozenset({"x-goog-iap-jwt-assertion"}),
    "mcp/oidc.py": frozenset({"openid-configuration"}),
    "mcp/http_transport.py": frozenset({"streamable_http_app"}),
}
_ATTRIBUTES = frozenset(
    {"PyJWKClient", "PyJWK", "PyJWKSet", "get_signing_key_from_jwt", "get_unverified_header", "streamable_http_app"}
)
_WHO_IS_AN_EMAIL_HOMES = {
    "core/models/operator_identity.py": frozenset({"GOOGLE_PLATFORM"}),
    "operators/operator_link.py": frozenset({"GOOGLE_PLATFORM"}),
    "mcp/sign_in.py": frozenset({"signed_in"}),
}
_WHO_IS_AN_EMAIL = frozenset({"GOOGLE_PLATFORM", "signed_in"})


def _markers(tree: ast.Module) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and node.value == "x-goog-iap-jwt-assertion":
            found.add(node.value)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and "openid-configuration" in node.value:
            found.add("openid-configuration")
        elif isinstance(node, ast.Attribute) and node.attr in _ATTRIBUTES:
            found.add(node.attr)
        elif isinstance(node, ast.Attribute) and node.attr == "decode" and isinstance(node.value, ast.Name):
            found |= {"jwt.decode"} if node.value.id == "jwt" else set()
    return found


def _who_is_an_email(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        match node:
            case ast.Attribute(attr=name) | ast.Name(id=name) | ast.alias(name=name):
                names.add(name)
    return names & _WHO_IS_AN_EMAIL


def test_no_module_besides_its_home_checks_a_sign_in_token_or_builds_the_http_app() -> None:
    found = {
        relative: sorted(names)
        for path, tree in src_modules()
        if (names := _markers(tree) - _HOMES.get(relative := str(path.relative_to(SRC_DIR)), frozenset()))
    }

    assert found == {}


def test_each_home_holds_its_markers() -> None:
    for home, markers in _HOMES.items():
        assert _markers(ast.parse((SRC_DIR / home).read_text(encoding="utf-8"))) == markers, home


def test_the_scan_sees_a_second_check_in_any_spelling(tmp_path: Path) -> None:
    planted = tmp_path / "planted.py"
    planted.write_text(
        "import jwt\n"
        "def who(request):\n"
        "    return jwt.decode(request.headers['x-goog-iap-jwt-assertion'], options={})\n"
        "def keys(issuer):\n"
        "    return jwt.get_unverified_header(issuer + '/.well-known/openid-configuration')\n"
        "def app(server):\n    return server.streamable_http_app()\n"
        "def text(raw):\n    return raw.decode()\n",
        encoding="utf-8",
    )

    assert _markers(ast.parse(planted.read_text(encoding="utf-8"))) == {
        "jwt.decode",
        "get_unverified_header",
        "openid-configuration",
        "x-goog-iap-jwt-assertion",
        "streamable_http_app",
    }


def test_no_module_besides_its_homes_decides_who_a_signed_in_email_is() -> None:
    found = {
        relative: sorted(names)
        for path, tree in src_modules()
        if (
            names := _who_is_an_email(tree)
            - _WHO_IS_AN_EMAIL_HOMES.get(relative := str(path.relative_to(SRC_DIR)), frozenset())
        )
    }

    assert found == {}


def test_each_home_of_the_email_decision_still_holds_it() -> None:
    for home, markers in _WHO_IS_AN_EMAIL_HOMES.items():
        assert _who_is_an_email(ast.parse((SRC_DIR / home).read_text(encoding="utf-8"))) == markers, home


def test_the_scan_sees_a_second_email_decision_in_any_spelling(tmp_path: Path) -> None:
    planted = tmp_path / "planted.py"
    planted.write_text(
        "from teatree.core.models.operator_identity import GOOGLE_PLATFORM\n"
        "def who(identities, email):\n    return identities.signed_in(email, signup_domain='x')\n",
        encoding="utf-8",
    )

    assert _who_is_an_email(ast.parse(planted.read_text(encoding="utf-8"))) == {"GOOGLE_PLATFORM", "signed_in"}
