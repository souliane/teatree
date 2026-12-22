"""The general status update names topics in words: a bare ticket, merge request or task number is refused."""

import pytest

from teatree.core.checking_report.status import (
    BareReferenceError,
    FeatureBlock,
    StatusByFeature,
    refuse_bare_references,
)


@pytest.mark.parametrize(
    "sentence",
    [
        "- Coordinator: PR #12 merged; nothing left. done.",
        "- Webhooks: merged !957; nothing left. done.",
        "- Rework: waiting on TODO-5.",
        "- Box: ticket 4 is blocked.",
        "- Box: merge request 9 is red.",
    ],
)
def test_a_sentence_naming_a_reference_by_number_is_refused(sentence: str) -> None:
    with pytest.raises(BareReferenceError):
        refuse_bare_references([sentence])


def test_a_word_labelled_link_whose_address_holds_a_number_passes() -> None:
    line = (
        "- Coordinator: [the coordinator change](https://github.com/o/r/pull/12) merged and live; nothing left. done."
    )

    assert refuse_bare_references([line]) == [line]


def test_the_status_block_refuses_a_feature_titled_with_a_number() -> None:
    with pytest.raises(BareReferenceError):
        StatusByFeature(features=[FeatureBlock(title="Coordinator #12", live=True)]).render()


def test_the_status_block_renders_a_topic_named_in_words() -> None:
    lines = StatusByFeature(features=[FeatureBlock(title="Coordinator", live=True)]).render()

    assert lines[0] == "Status by feature"
    assert lines[1].startswith("- Coordinator:")
