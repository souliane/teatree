"""Every text the factory composes for a merge request or its review request passes the check its words are held to."""

from collections.abc import Iterator
from pathlib import Path
from unittest import mock

import pytest
from django.test import TestCase

from teatree.colleague_review.review_rerequest import REPLY
from teatree.core.gates.pr_creation_refusal import pr_text_refusal
from teatree.core.management.commands.review_request_post import _DEFAULT_TITLE
from teatree.core.modelkit import gate_registry
from teatree.core.review.mr_metadata import auto_created_description, ensure_standard_body
from teatree.core.review.mr_text import NO_CHECKOUT_LINE, whole_change_brief_lines
from teatree.core.review.review_request_text import ANOTHER_LOOK, render_review_request
from teatree.loop.scanners.review_nag import _reask_text
from teatree.loop.scanners.review_request_resume import RESUME_REPLY_TEXT

_URL = "https://gitlab.example.com/group/repo/-/merge_requests/7"
_TITLE = "fix(review-request): the request posts its title and link"
_SECTION = "Configuration"
_SRC = Path(__file__).resolve().parents[3] / "src" / "teatree"


def _composed_texts() -> dict[str, str]:
    return {
        "review request": render_review_request(_DEFAULT_TITLE, _URL, overlay=""),
        "review re-request": render_review_request(ANOTHER_LOOK, REPLY.format(short_sha="7777777"), overlay=""),
        "review reminder": _reask_text("<@U0REVIEW1>", _URL).text,
        "resumed review request": render_review_request(RESUME_REPLY_TEXT, overlay=""),
        "description of a text given with no checkout": ensure_standard_body(
            _TITLE, required_sections=[_SECTION], unjudged=NO_CHECKOUT_LINE
        ),
        "description of a merge request no author wrote": auto_created_description(
            _TITLE, "", branch="wt/review-request", issue_url="https://gitlab.example.com/group/repo/-/issues/7"
        ),
        "merge request text brief": "\n".join(whole_change_brief_lines(None)),
    }


@pytest.fixture
def ledger() -> Iterator[None]:
    with mock.patch.dict(gate_registry._REGISTRY):
        gate_registry.register_resolver(gate_registry.OPEN_OBLIGATION, lambda _pk: False)
        yield


@pytest.mark.usefixtures("ledger")
class TestTheFactorysOwnWordsPassTheTextCheck(TestCase):
    def test_the_check_is_live_for_a_follow_up_note(self) -> None:
        assert pr_text_refusal(title=_TITLE, description="Follow-up of !6, for the points of its review.") is not None

    def test_no_composed_text_says_what_the_check_refuses(self) -> None:
        refused = {
            name: refusal
            for name, text in _composed_texts().items()
            if (refusal := pr_text_refusal(title=_TITLE, description=text))
        }

        assert refused == {}

    def test_a_configured_section_is_composed_with_the_line_that_says_nobody_judged_it(self) -> None:
        described = _composed_texts()["description of a text given with no checkout"]

        assert f"## {_SECTION}\n{NO_CHECKOUT_LINE}" in described


def test_the_ask_for_another_look_is_written_in_one_place() -> None:
    homes = [path for path in _SRC.rglob("*.py") if ANOTHER_LOOK in path.read_text(encoding="utf-8")]

    assert [path.relative_to(_SRC).as_posix() for path in homes] == ["core/review/review_request_text.py"]
