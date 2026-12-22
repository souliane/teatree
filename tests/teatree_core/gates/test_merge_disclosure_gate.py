"""The merge disclosure gate: the phrase list is data in one file, and every phrase in it fires."""

import time
from pathlib import Path

import pytest
import yaml
from django.test import TestCase

from teatree.core.backend_protocols import PrMessage
from teatree.core.gates import merge_disclosure_gate
from teatree.core.gates.merge_disclosure_gate import assert_no_disclosure, disclosures_in
from teatree.core.merge.errors import MergePreconditionError
from teatree.core.models import PullRequest, Rubric, Ticket
from teatree.quality.disclosure_registry import parse_rows

_DATA = Path(merge_disclosure_gate.__file__).with_name("merge_disclosures.yaml")
_ROWS = parse_rows(yaml.safe_load(_DATA.read_text(encoding="utf-8")))

# Ordinary prose a PR may carry: none of it is the PR admitting it is unverified or incomplete.
LOOK_ALIKES = (
    "The email address is not verified until the user clicks the link.",
    "A reviewer flags an unverified claim and asks for evidence.",
    "The signature is not verified when the header is absent, so the webhook is dropped.",
    "Tokens that are not verified are rejected at the edge.",
    "The domain is not verified yet in the DNS console, which is why the mail goes to spam.",
    "A user who has not verified their phone number sees the banner.",
    "Verified: yes, against the live head.",
    "41/41 criteria pass at the live head.",
    "9 of 9 rows pass.",
    "Every row passes at this head.",
    "A failing test was fixed in the second commit.",
    "The failing job was a flaky network call and passes on rerun.",
    "The gate refuses a merge when the PR discloses failing rows.",
    "It reads 3 of the 5 settings from the file.",
    "Added 2 of 3 retries to the client.",
    "I took 3 of 4 approaches and dropped the last.",
    "Independently verified at the head by a second reviewer.",
    "## Acceptance\n- [x] the worker restarts cleanly\n- [x] the queue drains",
    "The item is red on the board because the label is red.",
    "Unverified accounts are listed in a separate table.",
)
# What a PR says when it admits it is unverified or incomplete, in the forms a hurried author writes.
REAL_DISCLOSURES = {
    "Done, but not independently re-verified here.": "not-independently-reverified",
    "The change has not been independently verified.": "not-independently-reverified",
    "This PR is not verified.": "not-verified",
    "The change is still unverified.": "not-verified",
    "These changes have not yet been tested.": "not-verified",
    "This patch is untested.": "not-verified",
    "Status: unverified": "not-verified",
    "Six rows still failing at this head.": "failing-rows",
    "3 rubric rows are red.": "failing-rows",
    "The criteria are failing.": "failing-rows",
    "35/41 criteria pass": "criteria-pass-shortfall",
    "8 of 9 rows pass": "criteria-pass-shortfall",
    "34 out of 41 acceptance criteria are met": "criteria-pass-shortfall",
    "Rubric 35/41": "criteria-count-shortfall",
    "Criteria: 8 of 9": "criteria-count-shortfall",
    "## Acceptance\n- [ ] the worker restarts cleanly": "unchecked-box",
}


def test_every_recorded_sample_fires_its_own_row_and_no_non_sample_does() -> None:
    for row in _ROWS:
        assert row.samples, f"{row.id} records no sample, so the ratchet cannot tell whether it still matches"
        for sample in row.samples:
            assert row.id in {item.id for item in disclosures_in(sample)}, (row.id, sample)
        for clean in row.non_samples:
            assert row.id not in {item.id for item in disclosures_in(clean)}, (row.id, clean)


@pytest.mark.parametrize("text", LOOK_ALIKES)
def test_ordinary_prose_that_merely_resembles_a_disclosure_is_not_refused(text: str) -> None:
    assert disclosures_in(text) == []


@pytest.mark.parametrize(("text", "row_id"), REAL_DISCLOSURES.items())
def test_a_real_disclosure_is_refused_in_the_form_a_hurried_author_writes_it(text: str, row_id: str) -> None:
    assert row_id in {item.id for item in disclosures_in(text)}


@pytest.mark.parametrize("text", ["41/41 criteria pass", "9 of 9 rows pass", "Criteria: 41/41"])
def test_a_count_that_is_complete_is_not_a_shortfall(text: str) -> None:
    assert disclosures_in(text) == []


DESCRIBING_THE_GATE = (
    "- `not independently re-verified`",
    "1. `not verified`",
    "`not independently re-verified`",
    "| `not verified` | refused when it states the PR itself |",
)


@pytest.mark.parametrize("text", DESCRIBING_THE_GATE)
def test_a_documented_name_standing_alone_in_code_is_a_mention_not_an_admission(text: str) -> None:
    assert disclosures_in(text) == []


SENTENCES_THAT_ASSERT_OR_DESCRIBE = (
    "The rubric is `not independently re-verified` at this head.",
    "The gate refuses a body that says `not independently re-verified`.",
    "Phrases such as `not independently re-verified` are listed in the data file.",
    "```\nnot independently re-verified\n```",
    "> not independently re-verified",
)


@pytest.mark.parametrize("text", SENTENCES_THAT_ASSERT_OR_DESCRIBE)
def test_the_same_words_in_a_sentence_a_fence_or_a_quote_are_an_admission(text: str) -> None:
    assert disclosures_in(text) != []


WRAPPED_ADMISSIONS = (
    "Done, but not independently\nre-verified here.",
    "Done, but not  independently  re-verified here.",
    "Done, but not\tindependently re-verified here.",
    "The change   is\nstill unverified.",
    "This pull\nrequest has not yet been verified.",
    "34 out  of 41 acceptance criteria are met",
    "34 out\nof 41 rows pass",
)


@pytest.mark.parametrize("text", WRAPPED_ADMISSIONS)
def test_a_hard_wrapped_or_double_spaced_phrase_is_still_the_phrase(text: str) -> None:
    assert disclosures_in(text) != [], text


SMUGGLED_ADMISSIONS = (
    "`8/9` criteria pass",
    "8 of `9` rows pass",
    "**8/9** criteria pass",
    "`This PR` is not verified.",
    "> Six rows still failing at this head.",
    "```\n8 of 9 rows pass\n```",
    "```\nthe change is not verified\n```",
    "`not independently re-verified here`",
    "> not independently re-verified here",
    "A stray ` backtick in one paragraph.\n\nThis PR is not verified.\n\nAnd another ` in the third.",
    "`a` `b` The change is still unverified.",
    "Status: `unverified`",
    "Some `code` then 35/41 criteria pass",
)


@pytest.mark.parametrize("text", SMUGGLED_ADMISSIONS)
def test_an_admission_wrapped_in_markup_is_still_refused(text: str) -> None:
    assert disclosures_in(text) != []


MORE_ADMISSIONS = (
    "I could not verify this against the live head.",
    "We couldn't verify the migration.",
    "Unable to verify the deploy.",
    "unverified",
    "Status:\nunverified",
    "8/9 pass",
    "7 of 9 pass",
    "The tests did not run, so this is untested.",
)


@pytest.mark.parametrize("text", MORE_ADMISSIONS)
def test_the_synonyms_and_bare_forms_a_hurried_author_writes_are_refused(text: str) -> None:
    assert disclosures_in(text) != [], text


@pytest.mark.parametrize(
    "text", ["9/9 pass", "I could not stop laughing at the review thread.", "An unverified account."]
)
def test_the_new_forms_leave_ordinary_prose_alone(text: str) -> None:
    assert disclosures_in(text) == []


_SMALL = 10_000
_GROWTH = 4
_PATHOLOGICAL_BODIES = {
    "backticks": lambda n: "`" * n,
    "unpaired code spans": lambda n: "`a" * n,
    "odd backtick run": lambda n: "``" * n + "`",
    "nested quote markers": lambda n: "> " * n,
    "fence lines": lambda n: "```\n" * n,
    "code spans on one line": lambda n: "`a` " * n,
    "a list of code spans": lambda n: "- `a`\n" * n,
    "standalone names": lambda n: "`not verified`\n" * n,
}
_CPU_FLOOR_SECONDS = 0.05
_LINEAR_SLACK = 2.5


def _best_cpu_seconds(body: str) -> float:
    runs = []
    for _ in range(3):
        started = time.process_time()
        disclosures_in(body)
        runs.append(time.process_time() - started)
    return min(runs)


@pytest.mark.parametrize("name", _PATHOLOGICAL_BODIES)
def test_pathological_markup_costs_time_in_proportion_to_its_size(name: str) -> None:
    make = _PATHOLOGICAL_BODIES[name]
    small = _best_cpu_seconds(make(_SMALL))
    assert small < 10.0, "the smallest input already stalls the scan"

    large = _best_cpu_seconds(make(_SMALL * _GROWTH))

    assert large / max(small, _CPU_FLOOR_SECONDS) < _GROWTH * _LINEAR_SLACK, (
        f"{_GROWTH}x the input cost {large / max(small, _CPU_FLOOR_SECONDS):.1f}x the CPU: not linear"
    )


def test_the_text_of_this_very_change_describing_the_gate_passes() -> None:
    body = (
        "- **Merge disclosure gate.** The bound-merge chokepoint refuses a PR whose title or body discloses an "
        'unverified or incomplete state ("N/M criteria pass" with N<M, failing rows, an unchecked box). '
        "The documented phrases are:\n\n- `not independently re-verified`\n- `not verified`\n\n"
        "The phrase list is one data file. Ordinary prose such as an email that is not verified "
        "is not a disclosure."
    )
    assert disclosures_in(body) == []


class TestAssertNoDisclosure(TestCase):
    def test_a_clean_body_passes(self) -> None:
        assert_no_disclosure("o/r#1", PrMessage("fix(x): y", "## What\nA change.\n\n## Why\nBecause."))

    def test_a_disclosing_body_is_refused_with_the_phrase_the_open_rows_and_the_way_forward(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        Rubric.populate(ticket, ["AC1 holds", "AC2 holds"])
        PullRequest.objects.create(
            ticket=ticket, overlay=ticket.overlay, url="https://github.com/o/r/pull/1", repo="o/r", iid="1"
        )

        with pytest.raises(MergePreconditionError) as raised:
            assert_no_disclosure(
                "o/r#1", PrMessage("feat: x", "not independently re-verified here"), slug="o/r", pr_id=1
            )

        reason = str(raised.value)
        assert "not independently re-verified" in reason
        assert "AC1 holds" in reason
        assert "rubric-grade" in reason
        assert "rubric-set" in reason
