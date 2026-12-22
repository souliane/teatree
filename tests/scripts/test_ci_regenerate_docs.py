# test-path: cross-cutting — the subject is a scripts/ci script that reads the hook config's home.
"""CI regenerates exactly the pages whose generators stage their rewrite, with staging off, and reds on any change."""

import json
import shlex
import sys
from pathlib import Path

import pytest

from scripts.ci.regenerate_docs import generators, main
from scripts.hooks.generated_doc_staging import NO_STAGE_SETTING
from teatree.utils.prek_config import HOOK_CONFIG, PREK_CONFIG_NAMES
from tests._ci_workflows import REPO_ROOT
from tests._git_repo import make_git_repo, run_git
from tests.teatree_quality.test_generated_docs_and_durations import GENERATORS

WRITES = """\
import os
from pathlib import Path


def write_generated(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


write_generated(Path("docs/generated/page.md"), f"staging off: {os.environ.get('NAME', '')}\\n")
"""
PLAIN = 'from pathlib import Path\n\nPath("untouched.md").write_text("never run\\n", encoding="utf-8")\n'
FAILS = "import sys\n\nwrite_generated = None\nsys.exit(1)\n"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    python = shlex.quote(sys.executable)
    (tmp_path / "scripts/hooks").mkdir(parents=True)
    (tmp_path / "scripts/hooks/generate_page.py").write_text(WRITES.replace("NAME", NO_STAGE_SETTING))
    (tmp_path / "scripts/hooks/check_other.py").write_text(PLAIN)
    (tmp_path / HOOK_CONFIG).write_text(
        "repos:\n  - repo: local\n    hooks:\n"
        f"      - id: generate-page\n        entry: {python} scripts/hooks/generate_page.py\n"
        f"      - id: check-other\n        entry: {python} scripts/hooks/check_other.py\n"
    )
    make_git_repo(tmp_path)
    run_git(tmp_path, "add", ".")
    run_git(tmp_path, "commit", "-q", "-m", "base")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_the_generators_are_the_documented_ones_and_the_defaults_file() -> None:
    assert {generator.hook for generator in generators(REPO_ROOT)} == {
        *(generator.hook for generator in GENERATORS),
        "generate-defaults-toml",
    }


def test_a_new_page_reds_the_check_and_is_written_with_staging_off(repo: Path) -> None:
    assert main(["--check"]) == 1
    assert (repo / "docs/generated/page.md").read_text() == "staging off: 1\n"
    assert not (repo / "untouched.md").exists()


@pytest.mark.parametrize("keep_yaml", [False, True], ids=["toml-only", "toml-over-yaml"])
def test_the_toml_config_drives_document_regeneration(repo: Path, *, keep_yaml: bool) -> None:
    yaml_config = repo / HOOK_CONFIG
    if keep_yaml:
        yaml_config.write_text("repos: []\n", encoding="utf-8")
    else:
        yaml_config.unlink()
    entry = json.dumps(f"{shlex.quote(sys.executable)} scripts/hooks/generate_page.py", ensure_ascii=False)
    (repo / PREK_CONFIG_NAMES[0]).write_text(
        f'[[repos]]\nrepo = "local"\n[[repos.hooks]]\nid = "generate-page"\nentry = {entry}\n',
        encoding="utf-8",
    )

    assert main([]) == 0
    assert (repo / "docs/generated/page.md").read_text(encoding="utf-8") == "staging off: 1\n"


def test_a_page_equal_to_its_generator_output_passes(repo: Path) -> None:
    main([])
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "page")

    assert main(["--check"]) == 0


def test_a_failing_generator_lets_the_others_run_and_reds_the_pass(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / "scripts/hooks/generate_broken.py").write_text(FAILS)
    config = repo / HOOK_CONFIG
    python = shlex.quote(sys.executable)
    config.write_text(
        config.read_text().replace(
            "      - id: generate-page\n",
            f"      - id: generate-broken\n        entry: {python} scripts/hooks/generate_broken.py\n"
            "      - id: generate-page\n",
        )
    )

    assert main([]) == 1
    assert (repo / "docs/generated/page.md").read_text() == "staging off: 1\n"
    assert "these generators failed, each printed its own remedy above: generate-broken" in capsys.readouterr().out
