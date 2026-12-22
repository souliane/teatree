import pytest

from teatree.git_sha import is_full_git_sha, same_commit

SHA = "0123456789abcdef0123456789abcdef01234567"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (SHA, True),
        (SHA.upper(), False),
        (SHA[:39], False),
        (f"{SHA}0", False),
        ("main", False),
        ("", False),
    ],
)
def test_only_a_full_lowercase_commit_sha_is_valid(value: str, *, expected: bool) -> None:
    assert is_full_git_sha(value) is expected


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        (SHA, SHA, True),
        (SHA[:10], SHA, True),
        (SHA, SHA[:10], True),
        (SHA[:7], SHA, True),
        (SHA.upper(), SHA, True),
        (f" {SHA[:12]} ", SHA, True),
        (SHA[:6], SHA, False),
        (SHA[:10], f"{SHA[:9]}f{SHA[10:]}", False),
        ("a" * 64, "a" * 64, True),
        ("a" * 12, "a" * 64, True),
        ("a" * 64, "a" * 65, False),
        ("a" * 65, "a" * 64, False),
        (SHA[:10], SHA + "-not-hex", False),
        (SHA + "-not-hex", SHA[:10], False),
        ("main", "main", False),
        (SHA[:6], SHA[:6], False),
        ("main", SHA, False),
        ("", SHA, False),
        (SHA, "", False),
        ("", "", False),
    ],
)
def test_two_spellings_name_one_commit_only_by_equality_or_a_git_length_prefix(
    left: str, right: str, *, expected: bool
) -> None:
    assert same_commit(left, right) is expected
