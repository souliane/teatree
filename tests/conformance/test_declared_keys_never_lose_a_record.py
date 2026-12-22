"""A key the manifest recorded at the merge-base keeps a line, so a stored value never turns unknown unnoticed."""

import pytest

from teatree.config.cold_defaults import DEFAULTS_TOML
from teatree.config.declaration import validate_manifest_history
from teatree.utils import git
from tests._git_repo import ORIGIN_MAIN, merge_base_with_origin_main

MANIFEST = DEFAULTS_TOML.with_name("declared_keys.txt")


def manifest_at_merge_base() -> str:
    where = str(MANIFEST.parent)
    if not (base := merge_base_with_origin_main(where)):
        pytest.skip(f"this repository has no {ORIGIN_MAIN} sharing history with HEAD to compare the manifest with")
    return git.run_strict_verbatim(repo=where, args=["show", f"{base}:./{MANIFEST.name}"])


def test_the_manifest_keeps_every_key_and_disposition_of_the_merge_base() -> None:
    validate_manifest_history(manifest_at_merge_base(), MANIFEST.read_text(encoding="utf-8"))


def test_a_deleted_manifest_line_is_refused() -> None:
    base = MANIFEST.read_text(encoding="utf-8")
    first_key = next(line for line in base.splitlines() if line and not line.startswith(("#", "RETIRED ", "RENAMED ")))
    without = "\n".join(line for line in base.splitlines() if line != first_key) + "\n"
    with pytest.raises(ValueError, match="without a disposition"):
        validate_manifest_history(base, without)


def test_a_deleted_retired_line_is_refused() -> None:
    retired = next(line for line in MANIFEST.read_text(encoding="utf-8").splitlines() if line.startswith("RETIRED "))
    with pytest.raises(ValueError, match="historical disposition"):
        validate_manifest_history(f"{retired}\n", "")
