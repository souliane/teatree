"""One corpus generator — a second copy silently reverts the corpus.

``generate_corpus.py`` resolves its output from its own location
(``parents[2] / "evals"``). A copy of the generator anywhere outside
``scripts/eval/`` therefore writes into the same corpus while reading its
own, diverged declaration package — so running it rewrites committed scenario
prompts and restores retired matchers with no conflict and nothing to review:
the files it overwrites are generated, so the damage reads as a regeneration.

Nothing in CI invokes such a copy, so it would survive unnoticed. Latency is the hazard here, not the trigger.
"""

import subprocess
from pathlib import Path, PurePosixPath

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
GENERATOR_DIR = "scripts/eval"
GENERATOR = "generate_corpus.py"
DECLARATION_PKG = "corpus_gen"
CANONICAL = f"{GENERATOR_DIR}/{GENERATOR}"


def _tracked_paths() -> list[str]:
    listing = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return [name for name in listing.split("\0") if name]


def _is_corpus_generator(name: str) -> bool:
    parts = PurePosixPath(name).parts
    return parts[-1] == GENERATOR or DECLARATION_PKG in parts


@pytest.fixture(scope="module")
def corpus_generator_paths() -> list[str]:
    return [name for name in _tracked_paths() if _is_corpus_generator(name)]


class TestOneCorpusGenerator:
    def test_the_scan_finds_the_generator(self, corpus_generator_paths: list[str]) -> None:
        """Anti-vacuity: a scan that matched nothing would pass the guard below for free."""
        assert CANONICAL in corpus_generator_paths, (
            f"the scan did not find {CANONICAL}, so it proves nothing about duplicates. "
            f"It saw: {sorted(corpus_generator_paths)}"
        )

    def test_no_corpus_generator_outside_scripts_eval(self, corpus_generator_paths: list[str]) -> None:
        stray = sorted(name for name in corpus_generator_paths if not name.startswith(f"{GENERATOR_DIR}/"))
        assert not stray, (
            f"A second behavioral-eval corpus generator is tracked outside `{GENERATOR_DIR}/`:\n  "
            + "\n  ".join(stray)
            + "\nRunning this copy overwrites committed scenario YAML and fixtures from its own diverged "
            f"declaration — a silent revert. Delete it; `{CANONICAL}` is the only generator."
        )
