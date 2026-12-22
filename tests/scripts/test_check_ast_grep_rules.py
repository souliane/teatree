"""``scripts/hooks/check_ast_grep_rules.py`` runs the blocking ast-grep rules over a tree and fails loud."""

import importlib.util
import shutil
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

_spec = importlib.util.spec_from_file_location(
    "check_ast_grep_rules", REPO_ROOT / "scripts" / "hooks" / "check_ast_grep_rules.py"
)
assert _spec is not None
assert _spec.loader is not None
check_ast_grep_rules = importlib.util.module_from_spec(_spec)
sys.modules["check_ast_grep_rules"] = check_ast_grep_rules
_spec.loader.exec_module(check_ast_grep_rules)

_URL_HOST_IN_A_BASE_URL = {
    "interpolated_netloc": 'client = GitLabHTTPClient(token=token, base_url=f"https://{urlsplit(url).netloc}/api/v4")\n',
    "netloc_through_a_variable": 'client = Client(base_url=f"https://{parts.netloc}/api")\n',
    "parsed_hostname": "api = GitLabAPI(base_url=urlparse(url).hostname)\n",
}
_BASE_URL_FROM_THE_FORGE = {
    "trusted_base": "client = GitLabHTTPClient(token=token, base_url=trusted_forge_base(url))\n",
    "literal": 'client = GitLabHTTPClient(token=token, base_url="https://gitlab.com/api/v4")\n',
    "configured_host": 'client = Client(base_url=f"https://{settings.host}/api")\n',
}


def _tree_with(root: Path, sources: dict[str, str]) -> Path:
    shutil.copytree(REPO_ROOT / ".ast-grep", root / ".ast-grep")
    for name, source in sources.items():
        planted = root / "src" / "teatree" / "ops" / f"{name}.py"
        planted.parent.mkdir(parents=True, exist_ok=True)
        planted.write_text(source, encoding="utf-8")
    return root


def test_a_client_base_url_taken_from_a_url_host_blocks_and_one_from_the_forge_does_not(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _tree_with(tmp_path, _URL_HOST_IN_A_BASE_URL | _BASE_URL_FROM_THE_FORGE)

    assert check_ast_grep_rules.main(root) == 1

    findings = [line.split() for line in capsys.readouterr().err.splitlines()]
    assert {(rule, Path(location.rsplit(":", 1)[0]).stem) for rule, location in findings} == {
        ("forge-client-base-url-from-url-host", name) for name in _URL_HOST_IN_A_BASE_URL
    }
    assert {location.rsplit(":", 1)[1] for _, location in findings} == {"1"}


def test_a_tree_with_only_forge_base_urls_passes(tmp_path: Path) -> None:
    assert check_ast_grep_rules.main(_tree_with(tmp_path, _BASE_URL_FROM_THE_FORGE)) == 0


def test_a_tree_with_no_rules_fails_loud_instead_of_passing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / ".ast-grep" / "blocking").mkdir(parents=True)

    assert check_ast_grep_rules.main(tmp_path) == 2
    assert "could not run" in capsys.readouterr().err
