"""What a person or an agent wrote is shown with its code, links, bold words and lists, and nothing it holds is markup."""

import pytest

from teatree.dash.written_text import written_text


@pytest.mark.parametrize(
    ("written", "shown"),
    [
        ("Held off: `docs_refresh`, `evals`.", "<p>Held off: <code>docs_refresh</code>, <code>evals</code>.</p>"),
        (
            "See <https://example.test/loops|the loops page>.",
            '<p>See <a href="https://example.test/loops" target="_blank" rel="noopener">the loops page</a>.</p>',
        ),
        (
            "See [the ticket](https://example.test/5).",
            '<p>See <a href="https://example.test/5" target="_blank" rel="noopener">the ticket</a>.</p>',
        ),
        (
            "Read https://example.test/a.",
            '<p>Read <a href="https://example.test/a" target="_blank" rel="noopener">https://example.test/a</a>.</p>',
        ),
        ("*Two* wait and **one** runs", "<p><strong>Two</strong> wait and <strong>one</strong> runs</p>"),
        ("Open:\n- one\n- two\nDone.", "<p>Open:</p><ul><li>one</li><li>two</li></ul><p>Done.</p>"),
        ("one\ntwo\n\nthree", "<p>one<br>two</p><p>three</p>"),
        ("Run:\n```\nt3 loops run *all*\n```", "<p>Run:</p><pre><code>t3 loops run *all*</code></pre>"),
        ("a &lt;b&gt; &amp; c", "<p>a &lt;b&gt; &amp; c</p>"),
    ],
)
def test_the_marks_a_chat_message_uses_are_shown(written: str, shown: str) -> None:
    assert written_text(written) == shown


@pytest.mark.parametrize(
    "hostile",
    [
        "<script>alert(1)</script>",
        "`<img src=x onerror=alert(1)>`",
        '<https://example.test/"onmouseover="alert(1)|x>',
        "[x](https://example.test/<script>)",
        "[x](javascript:alert(1))",
        "```\n</code><script>alert(1)</script>\n```",
        "*<b onclick=alert(1)>*",
    ],
)
def test_nothing_in_the_text_becomes_markup_of_its_own(hostile: str) -> None:
    html = written_text(hostile)

    assert "<script" not in html
    assert "<img" not in html
    assert "<b " not in html
    assert 'href="javascript' not in html
    assert '"onmouseover' not in html
