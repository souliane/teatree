"""No word list exists, and the destination decides the personal and host detectors in one place.

Names in repository files are held by review. The detectors that stay carry no allow list, and a
proven-private destination runs only the credential one.
"""

import ast
import inspect
import re
from pathlib import Path

from teatree.config.known_settings import ALL_KNOWN_CONFIG_SETTINGS, RETIRED_CONFIG_SETTINGS
from teatree.config.value_visibility import is_secret
from teatree.hooks import privacy_generic_detectors
from teatree.hooks.privacy_generic_detectors import PUBLIC_ONLY_CATEGORIES, generic_findings

_ROOT = Path(__file__).resolve().parents[2]
_RETIRED_KEY = "banned" + "_term_registry"
_WORD_LIST = re.compile("banned" + r"[_-]?terms?\b|term_registry|TERM_REGISTRY|allowlist_terms|mask_exempt")
#: The only places the retired key may still be named: its tombstones.
_TOMBSTONES = frozenset(
    {
        "src/teatree/config/declared_keys.txt",
        "src/teatree/config/known_settings.py",
    }
)
_SCANNED = ("src", "hooks", "scripts")
_DETECTOR_CALLERS = frozenset({"src/teatree/core/gates/privacy_gate.py", "src/teatree/hooks/pushed_text.py"})
_SAMPLE = "mail person@firm.tld, /Users/person/x, 10.0.0.5, db.internal.corp, token " + "glpat-" + "X" * 20


def _sources() -> list[Path]:
    return [
        path
        for root in _SCANNED
        for path in (_ROOT / root).rglob("*")
        if path.suffix in {".py", ".sh", ".txt", ".toml", ".html"} and path.is_file()
    ]


def _relative(path: Path) -> str:
    return path.relative_to(_ROOT).as_posix()


def test_the_retired_key_is_refused_and_named_only_by_its_tombstones() -> None:
    assert _RETIRED_KEY not in ALL_KNOWN_CONFIG_SETTINGS
    assert RETIRED_CONFIG_SETTINGS[_RETIRED_KEY].startswith("retired:")
    assert is_secret(_RETIRED_KEY), "the stored row keeps its value masked until the row is dropped"
    naming = {
        _relative(path) for path in _sources() if _RETIRED_KEY in path.read_text(encoding="utf-8", errors="ignore")
    }
    assert naming == _TOMBSTONES


def test_no_source_keeps_a_word_list() -> None:
    carriers = {
        _relative(path)
        for path in _sources()
        if _relative(path) not in _TOMBSTONES and _WORD_LIST.search(path.read_text(encoding="utf-8", errors="ignore"))
    }
    assert carriers == set()


def test_the_detectors_take_no_allow_list() -> None:
    assert "allowlist" not in inspect.signature(generic_findings).parameters
    assert "allow" not in Path(privacy_generic_detectors.__file__).read_text(encoding="utf-8").replace(
        privacy_generic_detectors.PRIVACY_MARKER, ""
    )


def test_a_private_destination_runs_only_the_credential_detector() -> None:
    public = {finding.category for finding in generic_findings(_SAMPLE)}
    private = {finding.category for finding in generic_findings(_SAMPLE, private_destination=True)}
    assert public == {*PUBLIC_ONLY_CATEGORIES, "api_key"}
    assert private == {"api_key"}


def test_only_the_two_destination_aware_homes_call_the_detectors() -> None:
    callers = set()
    for path in _sources():
        if path.suffix != ".py" or path == Path(privacy_generic_detectors.__file__):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
                if name == "generic_findings":
                    callers.add(_relative(path))
    assert callers == _DETECTOR_CALLERS
