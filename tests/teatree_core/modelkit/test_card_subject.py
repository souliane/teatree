"""What an owner card is about: the subject line it opens with, and the subjects it refuses."""

import pytest

from teatree.core.modelkit.card_subject import COLLEAGUE_REFUSAL, CardSubject, SubjectKind

MR_URL = "https://gitlab.com/acme/web/-/merge_requests/97"


def test_a_merge_request_is_named_by_its_title_and_link_at_its_head() -> None:
    subject = CardSubject.merge_request(MR_URL, "Show the delivery date on the summary page", head="0123456789abcdef")

    assert subject.line() == f"About: <{MR_URL}|Show the delivery date on the summary page> at commit 0123456789ab"
    assert subject.problems() == []


def test_a_factory_matter_is_named_in_words_without_a_link() -> None:
    assert CardSubject.factory("The control database copy").line() == "About: The control database copy"


def test_the_title_is_shown_on_one_line_without_link_characters_and_in_full() -> None:
    subject = CardSubject.issue("https://gitlab.com/acme/x/-/issues/1", "Keep <the> rate | " + "steady " * 20)

    assert "\n" not in subject.title
    assert not set(subject.title) & set("<>|")
    assert subject.title == "Keep the rate " + " ".join(["steady"] * 20)


@pytest.mark.parametrize(
    "title", ["", "this pull request", "This merge request", "this ticket", "this one", "97", "#12", "!12", "repo#12"]
)
def test_a_title_that_names_nothing_is_refused(title: str) -> None:
    problems = CardSubject.merge_request(MR_URL, title).problems()

    assert len(problems) == 1
    assert "title" in problems[0]


def test_a_merge_request_or_issue_without_a_web_link_is_refused() -> None:
    assert CardSubject.merge_request("acme/x!12", "Keep the price steady").problems() == [
        "the merge request the card is about needs its web link"
    ]


def test_a_colleagues_merge_request_is_refused_with_the_reason() -> None:
    subject = CardSubject.merge_request(MR_URL, "Show the delivery date", colleague=True)

    assert subject.problems() == [COLLEAGUE_REFUSAL]
    assert "reviewed, commented on and approved by the factory" in COLLEAGUE_REFUSAL


def test_the_subject_round_trips_through_evidence() -> None:
    subject = CardSubject.merge_request(MR_URL, "Show the delivery date", head="abc", colleague=True)

    assert CardSubject.from_evidence(subject.to_evidence()) == subject
    assert CardSubject.from_evidence({"kind": "unknown", "title": "x"}) is None
    assert CardSubject.from_evidence("not a mapping") is None
    assert CardSubject.from_evidence(CardSubject.factory("A matter").to_evidence()) == CardSubject(
        SubjectKind.FACTORY, "A matter"
    )
