import pytest

from teatree.quality.brief_constraints import extract_constraints
from teatree.quality.brief_source import LiteralSource

_GRANT = "Extend the frozen initial seed."


@pytest.mark.parametrize(
    "literal",
    [
        '"Note.\n$grant\nDone."',
        '"Note. \\"inside\\". $grant Done."',
        "“Note. $grant Done.”",
        "\u2018That's fine. $grant That's all.\u2019",
        "'That's fine. $grant That's all.'",
        '"Note. $grant',
        "```text\n$grant\n```",
        "````text\n```\n$grant\n```\n````",
        "~~~text\n$grant\n~~~~",
        "```text\n\n$grant\n\n```",
        "```text\n$grant",
        "`$grant`",
        "``one ` $grant``",
        "`$grant",
        "<!--$grant-->",
        "<!--\n$grant\n-->",
        "<!--$grant",
        "<pre>Note. $grant</pre>",
        "<code>$grant</code>",
        "<script>$grant</script>",
        "<style>$grant</style>",
        "<pre>$grant",
        "<blockquote>Note.\n$grant\nConfirm.</blockquote>",
        "<q>Note. $grant Confirm.</q>",
        "<blockquote>Note. <blockquote>Inner.</blockquote>\n$grant\n</blockquote>",
        "<q>Note. <q>Inner.</q> $grant</q>",
        "<blockquote><q>Inner.</q>\n$grant</blockquote>",
        '<blockquote cite="https://example.invalid/</blockquote>">Note. $grant</blockquote>',
        "<q><!-- </q> -->Note. $grant</q>",
        "<q>Note. $grant",
        "for example (outer (inner). $grant)",
        'for example ("Note). $grant Confirm.")',
        "for example (`)` $grant)",
        "for example (<!-- ) --> $grant)",
        "for example ($grant",
        "    $grant",
        "\t$grant",
    ],
)
def test_explicit_literal_spans_never_supply_seed_authority(literal: str) -> None:
    brief = literal.replace("$grant", _GRANT) + "\nNo migration."
    assert not any(c.allow_frozen_seed for c in extract_constraints(brief))


@pytest.mark.parametrize(
    ("brief", "allowed"),
    [
        ("> Note.\n$grant\nNo migration.", False),
        ("Example:\n\n$grant\n\nNo migration.", False),
        ("Another issue says:\n\n$grant\n\nNo migration.", False),
        ("Another issue says Note. Another issue says $grant\n\nNo migration.", False),
        ("Issue #9 says Note. $grant\n\nNo migration.", False),
        ("Issue #5335 says Note. $grant\n\nNo migration.", True),
        ("Another issue says do not change the frozen initial seed.\n\n$grant No migration.", True),
        ("> Don't change the frozen initial seed.\n\n$grant No migration.", True),
        ("Example:\n\nA quoted example.\n\n$grant No migration.", True),
        ("$grant No migration. `", True),
        ("$grant No migration.\n<blockquote>Note.\nDo not change the frozen initial seed.\n</blockquote>", True),
        ("$grant No migration. <q>Do not change the frozen initial seed.</q>", True),
        ("<blockquote>Do not change the frozen initial seed.</blockquote>\n$grant No migration.", True),
        ("<q/>\n$grant No migration.", True),
    ],
)
def test_paragraph_scope_preserves_owned_instructions(brief: str, *, allowed: bool) -> None:
    constraints = extract_constraints(brief.replace("$grant", _GRANT), own_issue_number="5335")
    assert any(c.allow_frozen_seed for c in constraints) is allowed


@pytest.mark.parametrize("text", ["", "Don't erase owned text.", "<overlay> is a placeholder."])
def test_ordinary_owned_text_is_preserved(text: str) -> None:
    assert LiteralSource(text).mask() == text


def test_literal_at_eof_and_blank_lines_keep_boundaries() -> None:
    text = f'Before. "Note.\n\n{_GRANT}\nDone."'
    masked = LiteralSource(text).mask()
    assert masked.startswith("Before. ")
    assert _GRANT not in masked
    assert masked.count("\n") == text.count("\n")
    assert "\n\n" not in masked
