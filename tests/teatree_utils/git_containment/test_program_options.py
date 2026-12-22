import pytest

from teatree.utils.git_containment.program_options import program_word


@pytest.mark.parametrize(
    ("cmd", "word"),
    [
        (["git", "-C", "r", "fetch", "--upload-pack=touch x", "+a:b"], "--upload-pack=touch x"),
        (["git", "fetch", "--upl", "touch x", "origin"], "--upl"),
        (["git", "ls-remote", "--exec=touch x", "."], "--exec=touch x"),
        (["git", "push", "--e=touch x", "origin"], "--e=touch x"),
        (["git", "clone", "-utouch x", "a", "b"], "-utouch x"),
        (["git", "archive", "--exec", "touch x"], "--exec"),
        (["git", "log", "--output=written", "HEAD"], "--output=written"),
        (["git", "fetch", "--no-tags", "origin", "+a:b"], None),
        (["git", "ls-remote", "--exit-code", "origin", "main"], None),
        (["git", "push", "-u", "origin", "--repo=x", "topic"], None),
        (["git", "log", "--oneline", "--", "--output=x"], None),
        (["git", "commit", "-m", "--exec=x"], None),
        (["ls", "--exec=x"], None),
    ],
)
def test_a_word_git_would_read_as_a_program_or_an_output_file_is_named(cmd: list[str], word: str | None) -> None:
    assert program_word(cmd) == word
