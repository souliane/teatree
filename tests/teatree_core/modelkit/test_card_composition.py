"""What the card composer records on an owner card has one home, read the same way in Python and in the database."""

from django.test import TestCase

from teatree.core.modelkit.card_composition import (
    FAILURES_KEY,
    FIELDS,
    MANUAL_STEP,
    UNCHECKED,
    held_q,
    investigation_hold,
    wording_failures,
)
from teatree.core.models import DeferredQuestion
from tests._owner_channel import OWNER_CARD
from tests.conformance._one_home import files_carrying, flat
from tests.conformance._src_tree import SRC_DIR

HOME = "src/teatree/core/modelkit/card_composition.py"
_VERDICT = f"{MANUAL_STEP}find the customer handle"


def test_the_two_verdicts_are_worded_only_in_their_home() -> None:
    assert files_carrying(tuple(flat(verdict).rstrip(":") for verdict in (UNCHECKED, MANUAL_STEP))) == {HOME}


def test_only_the_home_spells_a_key_of_what_the_composer_records() -> None:
    spellings = {f"{quote}{key}{quote}" for key in FIELDS for quote in "\"'"}
    readers = {
        f"src/teatree/{path.relative_to(SRC_DIR).as_posix()}"
        for path in SRC_DIR.rglob("*.py")
        if any(spelling in path.read_text(encoding="utf-8") for spelling in spellings)
    }

    assert readers == {HOME}


def test_evidence_that_is_not_a_mapping_holds_nothing_and_counts_nothing() -> None:
    assert (investigation_hold(None), wording_failures(None), wording_failures({FAILURES_KEY: "3"})) == ("", 0, 0)


class TestTheDatabaseFilterAgreesWithTheVerdictReader(TestCase):
    def test_every_recorded_shape_reads_the_same_both_ways(self) -> None:
        shapes = {
            "no verdict": {"composition_error": "the model turn failed: timeout"},
            "nothing recorded": {},
            "verdict": {"composition_error": _VERDICT},
            "unchecked verdict": {"composition_error": f"{UNCHECKED}whether it is merged"},
            "verdict sent by the fallback": {
                "composition_error": _VERDICT,
                "composed_question": "Q?",
                "composition_fallback": True,
            },
            "verdict then a clean wording": {"composition_error": _VERDICT, "composed_question": "Q?"},
            "verdict released to the owner": {"composition_error": _VERDICT, "composition_released": True},
        }
        rows = {}
        for index, (shape, recorded) in enumerate(shapes.items()):
            row = DeferredQuestion.record("Keep trying?", dedupe_marker=f"shape:{index}", card=OWNER_CARD)
            DeferredQuestion.objects.filter(pk=row.pk).update(evidence={**row.evidence, **recorded})
            rows[shape] = row.pk

        in_database = set(DeferredQuestion.objects.filter(held_q()).values_list("pk", flat=True))
        in_python = {row.pk for row in DeferredQuestion.objects.all() if investigation_hold(row.evidence)}

        assert in_database == in_python
        assert in_python == {rows["verdict"], rows["unchecked verdict"], rows["verdict sent by the fallback"]}
