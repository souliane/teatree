"""The paste check recognises a message kept as shingle digests exactly as it recognises its text."""

import re

import pytest

from teatree.hooks import verbatim_paste as vp

_MESSAGE = (
    "this is a sample request sentence about the weekly order report and the colours of the parcel labels "
    "so that every parcel on the shelf can be found again before noon"
)
_OTHER = "the weekly report is due on friday before the planning call so please send the figures early"
_PROSE_RUN = " ".join(_MESSAGE.split()[:8])
_CODE = "```\n" + _MESSAGE + "\n```"


@pytest.mark.parametrize(
    "body",
    [
        f"> {_PROSE_RUN}",
        f"> {_MESSAGE}",
        f"intro {_MESSAGE} outro",
        f"> {' '.join(_MESSAGE.split()[:7])}",
        f"unrelated start and then {' '.join(_MESSAGE.split()[:8])}",
        f"Reproduce with:\n{_CODE}",
        "> nothing in common with it at all but quite a few words in one line",
    ],
)
def test_the_digests_of_a_message_give_the_verdict_its_text_gives(body: str) -> None:
    by_text = vp.scan_body(body, operator_messages=[_MESSAGE])
    by_digests = vp.scan_body(body, operator_messages=[vp.shingle_digests(_MESSAGE)])

    assert (by_digests.outcome, by_digests.words, by_digests.span) == (by_text.outcome, by_text.words, by_text.span)


def test_a_run_of_eight_words_is_reproduced_from_digests_alone_and_seven_is_not() -> None:
    digests = vp.shingle_digests(_MESSAGE)

    assert vp.scan_body(f"> {_PROSE_RUN}", operator_messages=[digests]).outcome == vp.REPRODUCED
    assert vp.scan_body(f"> {' '.join(_MESSAGE.split()[:7])}", operator_messages=[digests]).outcome == vp.CLEAN


def test_digests_and_texts_are_sources_side_by_side_and_another_message_clears_the_body() -> None:
    both = [_OTHER, vp.shingle_digests(_MESSAGE)]

    assert vp.scan_body(f"> {_PROSE_RUN}", operator_messages=both).outcome == vp.REPRODUCED
    assert vp.scan_body(f"> {_OTHER}", operator_messages=both).outcome == vp.REPRODUCED
    assert vp.scan_body(f"> {_PROSE_RUN}", operator_messages=[vp.shingle_digests(_OTHER)]).outcome == vp.CLEAN
    assert vp.scan_body(f"> {_PROSE_RUN}", operator_messages=[frozenset()]).outcome == vp.CLEAN
    assert vp.scan_body(f"> {_PROSE_RUN}", operator_messages=None).outcome == vp.UNKNOWN


def test_a_digest_is_a_short_hash_and_a_message_of_under_eight_words_has_none() -> None:
    digests = vp.shingle_digests(_MESSAGE)

    assert digests
    assert all(re.fullmatch(rf"[0-9a-f]{{{vp.SHINGLE_DIGEST_CHARACTERS}}}", digest) for digest in digests)
    assert not any(word in digest for digest in digests for word in ("please", "private", "page"))
    assert vp.shingle_digests("only seven words in this short message") == frozenset()


def test_a_very_long_message_keeps_its_first_four_thousand_shingles_only() -> None:
    digests = vp.shingle_digests(" ".join(f"w{n}" for n in range(vp.MAX_FINGERPRINTS_PER_MESSAGE + 500)))

    assert len(digests) == vp.MAX_FINGERPRINTS_PER_MESSAGE
