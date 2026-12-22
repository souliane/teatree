import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest

from teatree.docs_refresh_batch import build_batch, validate_batch
from teatree.quality.docs_history import stale_pages
from tests._docs_refresh import make_mapped_repository


def test_protected_pages_are_filtered_before_ranking_and_limiting(tmp_path: Path) -> None:
    root = make_mapped_repository(tmp_path)
    stale = stale_pages(root)
    protected = replace(stale[0], page=replace(stale[0].page, path="docs/BLUEPRINT.md"), changed_lines=10**6)
    generated = replace(
        stale[0], page=replace(stale[0].page, path="docs/generated/agent-roster.md"), changed_lines=10**6
    )
    batch = build_batch(root, [protected, generated, *stale], max_pages=1)
    assert [page["path"] for page in batch["pages"]] == [stale[0].page.path]


def test_batch_is_bounded_recoverable_and_rejects_changed_custody(tmp_path: Path) -> None:
    repository = make_mapped_repository(tmp_path)
    batch = build_batch(repository, stale_pages(repository), max_pages=5)
    selected = validate_batch(batch)
    assert len(selected["pages"]) == 5
    assert selected == json.loads(json.dumps(batch))
    broken = dict(batch, repository="other/project")
    with pytest.raises(ValueError, match="batch"):
        validate_batch(broken)


@pytest.fixture
def frozen_batch(tmp_path: Path) -> dict:
    repository = make_mapped_repository(tmp_path)
    return json.loads(json.dumps(build_batch(repository, stale_pages(repository), max_pages=1)))


def rehash(batch: dict) -> None:
    payload = {key: value for key, value in batch.items() if key != "batch_id"}
    batch["batch_id"] = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[
        :24
    ]


@pytest.mark.parametrize(
    ("location", "key", "value", "message"),
    [
        ((), "unexpected", True, "batch fields"),
        ((), "repository", None, "batch repository"),
        ((), "repository", "project", "batch repository"),
        (("pages", 0), "unexpected", True, "batch page"),
        (("pages", 0, "map_entry"), "unexpected", True, "map entry"),
        (("pages", 0, "map_entry"), "title", 42, "map text"),
        (("pages", 0, "map_entry"), "covers", ["../src/**"], "unsafe frozen"),
        (("pages", 0, "map_entry"), "covers", "src/**", "unsafe frozen"),
        (("pages", 0, "map_entry"), "covers", [None], "map list"),
        (("pages", 0, "map_entry"), "generated", "src/**", "map list"),
        (("pages", 0, "map_entry"), "generated", [42], "map list"),
        (("pages", 0, "map_entry"), "generated", [""], "map list"),
        (("pages", 0), "reviewed_at", "unreviewed", "review base"),
    ],
)
def test_signed_but_malformed_input_is_refused(
    frozen_batch: dict, location: tuple[str | int, ...], key: str, value: object, message: str
) -> None:
    target = frozen_batch
    for part in location:
        target = target[part]
    target[key] = value
    rehash(frozen_batch)
    with pytest.raises(ValueError, match=message):
        validate_batch(frozen_batch)


def test_identity_cannot_be_changed_independently_of_the_input(frozen_batch: dict) -> None:
    frozen_batch["batch_id"] = "0" * 24
    with pytest.raises(ValueError, match="identity"):
        validate_batch(frozen_batch)


@pytest.mark.parametrize("reviewed_at", ["introduced", "unreviewed", "not-a-commit"])
def test_review_marker_must_be_supported_even_when_both_copies_agree(frozen_batch: dict, reviewed_at: str) -> None:
    frozen_batch["pages"][0]["reviewed_at"] = reviewed_at
    frozen_batch["pages"][0]["map_entry"]["reviewed_at"] = reviewed_at
    rehash(frozen_batch)
    if reviewed_at == "not-a-commit":
        with pytest.raises(ValueError, match="review base"):
            validate_batch(frozen_batch)
    else:
        assert validate_batch(frozen_batch)["pages"][0]["reviewed_at"] == reviewed_at


@pytest.mark.parametrize("max_pages", [0, 6, True])
def test_invalid_batch_limit_is_refused_before_repository_access(tmp_path: Path, max_pages: int) -> None:
    with pytest.raises(ValueError, match="at most five"):
        build_batch(tmp_path, [], max_pages=max_pages)
