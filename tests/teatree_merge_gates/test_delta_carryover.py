import ast
import itertools
from collections.abc import Callable
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TypedDict, Unpack
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.approvals.authorizing_verdict import passing_verdict_at
from teatree.core.gates.anti_vacuity_gate import is_bound_to, is_complete, recorded_attestation
from teatree.core.models import MRReviewLock, ReviewVerdict, Rubric, Ticket
from teatree.merge_gates.delta_carryover import FileDelta, carry_over_deletion_only, deletion_only_refusal
from teatree.types import RawAPIDict
from teatree.utils.pr_ref import PrRef
from tests._factory_owned import SRC_ROOT, instance_sources
from tests._git_forge_fixtures import GitForge
from tests._merge_chain_fixtures import planned_ticket

_SLUG = "example-group/tooling/billingapi"
_REVIEWER = "reviewer-agent-1"
_OTHER_REVIEWER = "cold-reviewer-other"
_PROVEN = "tests/test_a.py::test_keep"
_pr_numbers = itertools.count(100)

_TEST_A = """import pytest

from app import route

pytestmark = pytest.mark.slow


@pytest.fixture(autouse=True)
def reset():
    route.reset()


def test_keep():
    assert route("/x") == 404


def test_redundant():
    assert route("/x") == 404


class TestGroup:
    def test_one(self):
        assert route("/y") == 404

    def test_two(self):
        assert route("/y") == 404
"""
_TEST_STORED = """import pytest

from app import route
from base import Base, Mixin


@pytest.mark.usefixtures("db")
class TestStored(
    Base,
    Mixin,
):
    def test_one(self):
        assert route("/z") == 404
"""
_APP = "def route(path):\n    return 404\n\n\ndef reset():\n    return None\n"
_BASE_FILES: dict[str, str | None] = {
    "app.py": _APP,
    "tests/test_a.py": _TEST_A,
    "tests/test_stored.py": _TEST_STORED,
    "tests/conftest.py": "import pytest\n",
    "docs/notes.md": "notes\n",
}


def _without(text: str, *snippets: str) -> str:
    for snippet in snippets:
        assert snippet in text
        text = text.replace(snippet, "")
    return text


_REDUNDANT = '\n\ndef test_redundant():\n    assert route("/x") == 404\n'
_TWO = '\n    def test_two(self):\n        assert route("/y") == 404\n'
_KEEP = '\n\ndef test_keep():\n    assert route("/x") == 404\n'
_AUTOUSE = "\n@pytest.fixture(autouse=True)\ndef reset():\n    route.reset()\n\n"
_MARK = "pytestmark = pytest.mark.slow\n\n"
_DECORATOR = '@pytest.mark.usefixtures("db")\n'
_MIXIN = "    Mixin,\n"
_GROUP = '\n\nclass TestGroup:\n    def test_one(self):\n        assert route("/y") == 404\n' + _TWO

_DELETING_REDUNDANT: dict[str, str | None] = {"tests/test_a.py": _without(_TEST_A, _REDUNDANT)}

_GENERATED = "docs/generated/management-commands.md"
_VENDORED_GENERATED = "docs/generated/hook-gates.md"

_PROBE = "tests/test_probe.py"
_TEST_PROBE = """import pytest


class TestOuter:
    class TestInner:
        def test_nested(self):
            assert 1


@pytest.mark.parametrize("v", [1, 2])
def test_param(v):
    assert v


class TestParent:
    def test_inherited(self):
        assert 1

    def test_sibling(self):
        assert 1


class TestChild(TestParent):
    pass


def test_other():
    assert 1
"""
_NESTED = "class TestOuter:\n    class TestInner:\n        def test_nested(self):\n            assert 1\n\n\n"
_PARAM = '@pytest.mark.parametrize("v", [1, 2])\ndef test_param(v):\n    assert v\n\n\n'
_OTHER = "\n\ndef test_other():\n    assert 1\n"
_INHERITED = "    def test_inherited(self):\n        assert 1\n\n"
_PROBE_BASE: dict[str, str | None] = {_PROBE: _TEST_PROBE}
_PROBE_SHAPES: dict[str, tuple[str, dict[str, str | None], str]] = {
    "a parametrized id whose function is deleted": (
        f"{_PROBE}::test_param[1]",
        {_PROBE: _without(_TEST_PROBE, _PARAM)},
        "deletes the proven test test_param",
    ),
    "a nested class id whose test is deleted": (
        f"{_PROBE}::TestOuter::TestInner::test_nested",
        {_PROBE: _without(_TEST_PROBE, _NESTED)},
        "deletes the proven test TestOuter.TestInner.test_nested",
    ),
    "an id in a test module deleted whole": (
        f"{_PROBE}::test_other",
        {_PROBE: None},
        "deletes the proven test test_other",
    ),
    "an id only inherited at the base, with nothing proven deleted": (
        f"{_PROBE}::TestChild::test_inherited",
        {_PROBE: _without(_TEST_PROBE, _OTHER)},
        "resolves to no test at the base",
    ),
    "an id only inherited at the base, with its parent's test deleted": (
        f"{_PROBE}::TestChild::test_inherited",
        {_PROBE: _without(_TEST_PROBE, _INHERITED)},
        "resolves to no test at the base",
    ),
}


class _RecordingForge:
    def __init__(self, forge: GitForge, truncated: str = "", while_reading: Callable[[], object] | None = None) -> None:
        self.forge = forge
        self.truncated = truncated
        self.while_reading = while_reading
        self.compares: list[tuple[str, str]] = []

    def compare(self, base: str, head: str) -> RawAPIDict:
        self.compares.append((base, head))
        comparison = self.forge.compare(base, head)
        if self.truncated == "compare_timeout":
            return {**comparison, "diffs": [], "compare_timeout": True}
        entries = [entry for entry in comparison.get("diffs") or [] if isinstance(entry, dict)]
        return (
            {**comparison, "diffs": [{**entry, self.truncated: True} for entry in entries]}
            if self.truncated
            else comparison
        )

    def file_text(self, path: str, ref: str) -> str:
        if self.while_reading:
            self.while_reading()
        return self.forge.file_text(path, ref)


class _Setup(TypedDict, total=False):
    side_branch: bool
    base_extra: dict[str, str | None]
    proven: list[str]
    truncated: str
    graded: str
    attested: bool
    intermediate: dict[str, str | None]
    holds: dict[str, str]
    earlier_hold: bool
    base_hold: str
    hold_while_reading: str
    second_lane: str


class _Scenario(TestCase):
    """A reviewed, graded and attested head H1 in a real repository, and one push on top of it."""

    def _run(self, h2_files: dict[str, str | None], **setup: Unpack[_Setup]) -> tuple[str, str, bool]:
        pr_id = next(_pr_numbers)
        ticket = planned_ticket(Ticket.State.REVIEW_REQUESTED)
        directory = Path(self.enterContext(TemporaryDirectory()))
        forge = GitForge(directory)
        base = forge.commit({**_BASE_FILES, **setup.get("base_extra", {})})
        ref = PrRef(slug=_SLUG, pr_id=pr_id, host_kind="gitlab")
        if setup.get("earlier_hold"):
            ReviewVerdict.record(
                pr_id=pr_id, slug=_SLUG, reviewed_sha="1" * 40, verdict="hold", reviewer_identity=_OTHER_REVIEWER
            )
        if reviewer := setup.get("base_hold"):
            ReviewVerdict.record(pr_id=pr_id, slug=_SLUG, reviewed_sha=base, verdict="hold", reviewer_identity=reviewer)
        ReviewVerdict.record(
            pr_id=pr_id, slug=_SLUG, reviewed_sha=base, verdict="merge_safe", reviewer_identity=_REVIEWER
        )
        if lane := setup.get("second_lane"):
            ReviewVerdict.record(
                pr_id=pr_id, slug=_SLUG, reviewed_sha=base, verdict="merge_safe", reviewer_identity=lane
            )
        rubric = Rubric.populate(ticket, ["GET /x answers 404 for an unknown route"])
        rubric.apply_grades(
            [{"ordinal": 0, "status": setup.get("graded", "pass"), "rationale": _PROVEN}],
            grader_identity=_REVIEWER,
            reviewed_sha=base,
        )
        proven = setup.get("proven", [_PROVEN])
        if setup.get("attested", True):
            ticket.record_anti_vacuity_attestation(base, "AC1 is pinned by test_keep", proven, no_new_tests=not proven)
        intermediate = forge.commit(setup["intermediate"]) if "intermediate" in setup else ""
        head = forge.merge_side_branch(h2_files) if setup.get("side_branch") else forge.commit(h2_files)
        for where, reviewer in setup.get("holds", {}).items():
            ReviewVerdict.record(
                pr_id=pr_id,
                slug=_SLUG,
                reviewed_sha={"intermediate": intermediate, "head": head}[where],
                verdict="hold",
                reviewer_identity=reviewer,
            )
        holder = setup.get("hold_while_reading", "")
        hold_now = (
            partial(
                ReviewVerdict.record,
                pr_id=pr_id,
                slug=_SLUG,
                reviewed_sha=head,
                verdict="hold",
                reviewer_identity=holder,
            )
            if holder
            else None
        )
        self.merge_request, self.ref = _RecordingForge(forge, setup.get("truncated", ""), hold_now), ref

        result = carry_over_deletion_only(self.merge_request, ticket=ticket, ref=ref, head=head)

        carried = passing_verdict_at(slug=_SLUG, pr_id=pr_id, head_sha=head) is not None
        assert result.carried == carried, result.reason
        self.ticket, self.base, self.head, self.rubric, self.pr_id = ticket, base, head, rubric, pr_id
        return result.reason, head, result.carried


class TestADeletionOnlyPushCarriesEveryVerdictToItsNewHead(_Scenario):
    def test_deleting_whole_tests_carries_the_review_the_rubric_and_the_attestation(self) -> None:
        new_text = _without(_TEST_A, _REDUNDANT, _TWO)

        reason, head, carried = self._run({"tests/test_a.py": new_text})

        assert carried, reason
        assert self.rubric.is_fully_passed_at(head)
        attestation = recorded_attestation(self.ticket, head)
        assert is_bound_to(attestation, head)
        assert is_complete(attestation)
        assert attestation["proven_tests"] == [_PROVEN]
        [entry] = Ticket.objects.get(pk=self.ticket.pk).extra["delta_carryovers"]
        assert (entry["from"], entry["to"], entry["files"]) == (self.base, head, ["tests/test_a.py"])
        assert entry["deleted_lines"] > 0

    def test_deleting_a_whole_test_class_carries_too(self) -> None:
        reason, _head, carried = self._run({"tests/test_a.py": _without(_TEST_A, _GROUP)})

        assert carried, reason

    def test_deleting_a_whole_test_file_holding_a_decorated_class_carries_too(self) -> None:
        reason, _head, carried = self._run({"tests/test_stored.py": None})

        assert carried, reason

    def test_a_proven_test_in_an_unchanged_file_keeps_the_carry(self) -> None:
        reason, _head, carried = self._run(
            {"tests/test_a.py": _without(_TEST_A, _REDUNDANT)},
            proven=[_PROVEN, "tests/test_stored.py::TestStored::test_one", "tests/test_a.py::TestGroup::test_one[x-1]"],
        )

        assert carried, reason

    def test_a_push_with_nothing_proven_carries_when_the_attestation_says_no_new_tests(self) -> None:
        reason, _head, carried = self._run({"tests/test_a.py": _without(_TEST_A, _REDUNDANT)}, proven=[])

        assert carried, reason

    def test_deleting_a_whole_test_file_and_its_imports_carries_too(self) -> None:
        other = "import os\n\n\ndef test_other():\n    assert os\n"

        reason, _head, carried = self._run({"tests/test_b.py": None}, base_extra={"tests/test_b.py": other})

        assert carried, reason

    def test_the_deletions_of_every_probed_shape_carry_when_no_proven_test_is_among_them(self) -> None:
        for case, (_proven_id, files, _expected) in _PROBE_SHAPES.items():
            with self.subTest(case=case):
                reason, _head, carried = self._run(files, base_extra=_PROBE_BASE)

                assert carried, reason


class TestAPushThatOnlyRegeneratesGeneratedDocsCarriesWithoutAReview(_Scenario):
    def test_an_edited_generated_doc_carries_the_review_the_rubric_and_the_attestation(self) -> None:
        reason, head, carried = self._run({_GENERATED: "regenerated\n"}, base_extra={_GENERATED: "old\n"})

        assert carried, reason
        assert "generated docs" in reason
        assert self.rubric.is_fully_passed_at(head)
        assert is_complete(recorded_attestation(self.ticket, head))

    def test_a_new_and_a_deleted_generated_doc_carry_too(self) -> None:
        reason, _head, carried = self._run(
            {"docs/generated/new.md": "new\n", "docs/generated/old.md": None},
            base_extra={"docs/generated/old.md": "x\n"},
        )

        assert carried, reason

    def test_a_generated_doc_at_the_repository_root_carries_too(self) -> None:
        reason, _head, carried = self._run(
            {"docs/generated/commands.md": "regenerated\n"}, base_extra={"docs/generated/commands.md": "old\n"}
        )

        assert carried, reason

    def test_every_kind_of_file_the_generated_docs_hold_carries(self) -> None:
        kinds = {
            "markdown": "docs/generated/management-commands.md",
            "json": "docs/generated/management-commands.json",
            "html in a subdirectory": "docs/generated/dashboard/admin-index.html",
        }
        for kind, path in kinds.items():
            with self.subTest(kind=kind):
                reason, _head, carried = self._run({path: "regenerated\n"}, base_extra={path: "old\n"})

                assert carried, reason

    def test_a_generated_doc_renamed_within_the_generated_docs_carries_too(self) -> None:
        reason, _head, carried = self._run(
            {_VENDORED_GENERATED: None, "docs/generated/gates.md": "same\n"},
            base_extra={_VENDORED_GENERATED: "same\n"},
        )

        assert carried, reason

    def test_a_generated_doc_beside_a_deleted_test_carries_in_one_push(self) -> None:
        reason, _head, carried = self._run(
            {_GENERATED: "regenerated\n", "tests/test_a.py": _without(_TEST_A, _REDUNDANT)}
        )

        assert carried, reason

    def test_every_reviewer_lane_standing_at_the_base_is_carried_to_the_new_head(self) -> None:
        _reason, head, carried = self._run({_VENDORED_GENERATED: "regenerated\n"}, second_lane=_OTHER_REVIEWER)

        lanes = {
            row.reviewer_identity
            for row in ReviewVerdict.objects.verdicts_at(slug=_SLUG, pr_id=self.pr_id, head_sha=head)
        }
        assert carried
        assert lanes == {_REVIEWER, _OTHER_REVIEWER}


class TestEveryOtherPushKeepsTheFullChain(_Scenario):
    def test_a_generated_doc_beside_a_code_change_keeps_the_full_chain(self) -> None:
        reason, _head, carried = self._run({_GENERATED: "regenerated\n", "app.py": _APP + "\n# changed\n"})

        assert not carried
        assert "not a test module" in reason

    def test_a_hand_written_doc_keeps_the_full_chain(self) -> None:
        reason, _head, carried = self._run({"docs/guide.md": "written by hand\n"})

        assert not carried
        assert "not a test module" in reason

    def test_a_path_that_escapes_the_generated_directory_keeps_the_full_chain(self) -> None:
        _reason, _head, carried = self._run({"docs/generated/../guide.md": "x\n"})

        assert not carried

    def test_a_file_that_is_not_documentation_keeps_the_full_chain_under_a_generated_root(self) -> None:
        not_documentation: dict[str, dict[str, str | None]] = {
            "a python file": {"docs/generated/helper.py": "VALUE = 1\n"},
            "a test module": {"docs/generated/test_helper.py": _TEST_A},
            "a file with no extension": {"docs/generated/notes": "x\n"},
        }
        for case, files in not_documentation.items():
            with self.subTest(case=case):
                reason, _head, carried = self._run(files)

                assert not carried, reason

    def test_a_directory_outside_the_known_generated_roots_keeps_the_full_chain(self) -> None:
        outside: dict[str, dict[str, str | None]] = {
            "under src": {"src/docs/generated/notes.md": "x\n"},
            "under a nested package": {"packages/api/docs/generated/notes.md": "x\n"},
            "beside the generated directory": {"docs/notes.md": "x\n"},
        }
        for case, files in outside.items():
            with self.subTest(case=case):
                reason, _head, carried = self._run(files)

                assert not carried, reason

    def test_a_file_renamed_into_the_generated_docs_keeps_the_full_chain(self) -> None:
        moved_in: dict[str, dict[str, str | None]] = {
            "a code file at the repository root": {"app.py": None, "docs/generated/app.md": _APP},
            "a code file in a nested root": {"app.py": None, "docs/generated/app.md": _APP},
            "a code file keeping its suffix": {"app.py": None, "docs/generated/app.py": _APP},
            "a test file": {"tests/test_a.py": None, "docs/generated/test_a.md": _TEST_A},
        }
        for case, files in moved_in.items():
            with self.subTest(case=case):
                reason, _head, carried = self._run(files)

                assert not carried, reason

    def test_a_generated_doc_renamed_out_of_the_generated_docs_keeps_the_full_chain(self) -> None:
        reason, _head, carried = self._run(
            {_GENERATED: None, "docs/guide.md": "same\n"}, base_extra={_GENERATED: "same\n"}
        )

        assert not carried, reason

    def test_each_case_is_refused_and_records_nothing_at_the_new_head(self) -> None:
        added_line = _TEST_A.replace(
            'assert route("/x") == 404\n\n\ndef test_redundant',
            'assert route("/x") == 404\n    assert True\n\n\ndef test_redundant',
        )
        cases: dict[str, tuple[dict[str, str | None], bool, str]] = {
            "an added line": ({"tests/test_a.py": added_line}, False, "gains"),
            "a production file": (
                {"app.py": _APP.replace("\n\n\ndef reset():\n    return None\n", "\n")},
                False,
                "not a test module",
            ),
            "a non-python file": ({"docs/notes.md": None}, False, "not a test module"),
            "conftest.py": ({"tests/conftest.py": None}, False, "not a test module"),
            "a deleted autouse fixture": (
                {"tests/test_a.py": _without(_TEST_A, _AUTOUSE)},
                False,
                "outside its test functions",
            ),
            "a removed class decorator": (
                {"tests/test_stored.py": _without(_TEST_STORED, _DECORATOR)},
                False,
                "decorators or bases",
            ),
            "a removed base class": (
                {"tests/test_stored.py": _without(_TEST_STORED, _MIXIN)},
                False,
                "decorators or bases",
            ),
            "a deleted pytestmark": (
                {"tests/test_a.py": _without(_TEST_A, _MARK)},
                False,
                "outside its test functions",
            ),
            "a merge commit between the heads": (
                {"tests/test_side.py": "def test_s():\n    assert True\n"},
                True,
                "merge commit",
            ),
            "a deleted proven test": ({"tests/test_a.py": _without(_TEST_A, _KEEP)}, False, "proven test"),
            "an edited proven test": (
                {
                    "tests/test_a.py": _TEST_A.replace(
                        'def test_keep():\n    assert route("/x") == 404',
                        'def test_keep():\n    assert route("/x") != 200',
                    )
                },
                False,
                "gains",
            ),
            "a new test file": ({"tests/test_new.py": "def test_n():\n    assert True\n"}, False, "new or renamed"),
        }
        for case, (files, side_branch, expected) in cases.items():
            with self.subTest(case=case):
                reason, head, carried = self._run(files, side_branch=side_branch)

                assert not carried
                assert expected in reason, reason
                assert "delta_carryovers" not in (Ticket.objects.get(pk=self.ticket.pk).extra or {})
                assert recorded_attestation(self.ticket, head) == {}

    def test_a_proven_entry_that_names_no_test_at_the_base_keeps_the_full_chain(self) -> None:
        deleting_a_redundant_test = {"tests/test_a.py": _without(_TEST_A, _REDUNDANT)}
        cases: dict[str, tuple[list[str], dict[str, str | None]]] = {
            "prose": (["remove the 422 mapping -> 21 failed"], deleting_a_redundant_test),
            "prose beside a well-formed id": ([_PROVEN, "the 422 mapping is pinned"], deleting_a_redundant_test),
            "a ./-rooted id whose test is deleted": (
                ["./tests/test_a.py::test_keep"],
                {"tests/test_a.py": _without(_TEST_A, _KEEP)},
            ),
            "a differently rooted id": (["repo/tests/test_a.py::test_keep"], deleting_a_redundant_test),
            "an id with no test name": (["tests/test_a.py"], deleting_a_redundant_test),
            "an id naming a test the unchanged file never had": (
                ["tests/test_stored.py::TestStored::test_missing"],
                deleting_a_redundant_test,
            ),
            "an id naming a test the changed file never had": (
                ["tests/test_a.py::test_ghost"],
                deleting_a_redundant_test,
            ),
        }
        for case, (proven, files) in cases.items():
            with self.subTest(case=case):
                reason, head, carried = self._run(files, proven=proven)

                assert not carried
                assert "resolves to no test at the base" in reason, reason
                assert "delta_carryovers" not in (Ticket.objects.get(pk=self.ticket.pk).extra or {})
                assert recorded_attestation(self.ticket, head) == {}

    def test_a_proven_id_of_each_probed_shape_keeps_the_full_chain(self) -> None:
        for case, (proven_id, files, expected) in _PROBE_SHAPES.items():
            with self.subTest(case=case):
                reason, head, carried = self._run(files, base_extra=_PROBE_BASE, proven=[_PROVEN, proven_id])

                assert not carried
                assert expected in reason, reason
                assert "delta_carryovers" not in (Ticket.objects.get(pk=self.ticket.pk).extra or {})
                assert recorded_attestation(self.ticket, head) == {}

    def test_a_base_without_a_complete_attestation_or_a_passed_rubric_keeps_the_full_chain(self) -> None:
        deletion = {"tests/test_a.py": _without(_TEST_A, _REDUNDANT)}
        cases = {
            "no attestation at the base": ({"attested": False}, "no complete anti-vacuity attestation"),
            "a rubric criterion that failed at the base": ({"graded": "fail"}, "the rubric is not fully passed"),
        }
        for case, (options, expected) in cases.items():
            with self.subTest(case=case):
                reason, head, carried = self._run(deletion, **options)

                assert not carried
                assert expected in reason, reason
                assert "delta_carryovers" not in (Ticket.objects.get(pk=self.ticket.pk).extra or {})
                assert recorded_attestation(self.ticket, head) == {}

    def test_a_diff_the_forge_did_not_return_whole_keeps_the_full_chain_and_says_so(self) -> None:
        for truncation in ("compare_timeout", "collapsed", "too_large"):
            with self.subTest(truncation=truncation):
                reason, head, carried = self._run(
                    {"tests/test_a.py": _without(_TEST_A, _REDUNDANT)}, truncated=truncation
                )

                assert not carried
                assert reason == "the forge did not return the whole diff"
                assert recorded_attestation(self.ticket, head) == {}

    def test_a_refused_head_is_remembered_so_the_forge_is_read_once(self) -> None:
        _reason, head, carried = self._run({"app.py": None})
        assert not carried

        again = carry_over_deletion_only(self.merge_request, ticket=self.ticket, ref=self.ref, head=head)

        assert not again.carried
        assert again.reason == "app.py is not a test module"
        assert len(self.merge_request.compares) == 1

    def test_a_review_still_in_flight_keeps_the_full_chain(self) -> None:
        self.enterContext(patch.object(MRReviewLock, "active_lock_for", return_value=object()))

        reason, _head, carried = self._run({"tests/test_a.py": _without(_TEST_A, _REDUNDANT)})

        assert not carried
        assert "in flight" in reason


class TestAnIndependentHoldKeepsTheFullChain(_Scenario):
    def _held_at_head_by(self, reviewer: str) -> tuple[str, str]:
        reason, head, carried = self._run(_DELETING_REDUNDANT, holds={"head": reviewer})
        assert not carried
        return reason, head

    def test_a_hold_another_reviewer_recorded_at_the_new_head_is_not_carried_over(self) -> None:
        reason, head = self._held_at_head_by(_OTHER_REVIEWER)

        assert f"a hold from {_OTHER_REVIEWER} stands at {head[:8]}" == reason
        assert recorded_attestation(self.ticket, head) == {}
        assert "delta_carryovers" not in (Ticket.objects.get(pk=self.ticket.pk).extra or {})

    def test_the_base_reviewers_own_hold_at_the_new_head_is_not_overwritten_by_the_carry(self) -> None:
        _reason, head = self._held_at_head_by(_REVIEWER)

        [standing] = ReviewVerdict.objects.filter(reviewed_sha=head)
        assert standing.verdict == ReviewVerdict.Verdict.HOLD

    def test_a_hold_at_an_intermediate_head_the_carry_never_reached_is_not_carried_over(self) -> None:
        reason, _head, carried = self._run(
            {"tests/test_a.py": _without(_TEST_A, _REDUNDANT, _TWO)},
            intermediate=_DELETING_REDUNDANT,
            holds={"intermediate": _OTHER_REVIEWER},
        )

        assert not carried
        assert reason.startswith(f"a hold from {_OTHER_REVIEWER} stands at ")

    def test_a_hold_at_an_intermediate_head_the_carry_did_reach_keeps_the_full_chain(self) -> None:
        reason, intermediate, carried = self._run(_DELETING_REDUNDANT)
        assert carried, reason
        ReviewVerdict.record(
            pr_id=self.ref.pr_id,
            slug=_SLUG,
            reviewed_sha=intermediate,
            verdict="hold",
            reviewer_identity=_OTHER_REVIEWER,
        )
        head = self.merge_request.forge.commit({"tests/test_a.py": _without(_TEST_A, _REDUNDANT, _TWO)})

        again = carry_over_deletion_only(self.merge_request, ticket=self.ticket, ref=self.ref, head=head)

        assert not again.carried
        assert passing_verdict_at(slug=_SLUG, pr_id=self.ref.pr_id, head_sha=head) is None

    def test_a_hold_another_reviewer_left_at_the_base_head_is_not_laundered_by_the_carry(self) -> None:
        reason, head, carried = self._run(_DELETING_REDUNDANT, base_hold=_OTHER_REVIEWER)

        assert not carried
        assert reason == f"a hold from {_OTHER_REVIEWER} stands at {self.base[:8]}"
        assert recorded_attestation(self.ticket, head) == {}

    def test_a_hold_recorded_while_the_forge_is_read_is_not_carried_over(self) -> None:
        reason, _head, carried = self._run(_DELETING_REDUNDANT, hold_while_reading=_OTHER_REVIEWER)

        assert not carried
        assert reason.startswith(f"the carry was refused: a hold from {_OTHER_REVIEWER} stands at ")

    def test_a_hold_recorded_before_the_base_was_reviewed_does_not_block_the_carry(self) -> None:
        reason, _head, carried = self._run(_DELETING_REDUNDANT, earlier_hold=True)

        assert carried, reason


class TestTheClassifierOverSources:
    @staticmethod
    def _delta(before: str, after: str, *, path: str = "tests/test_x.py", added: int = 0) -> FileDelta:
        return FileDelta(
            path=path,
            old_path=path,
            new_file=False,
            renamed=False,
            added_lines=added,
            removed_lines=1,
            before=before,
            after=after,
        )

    def test_whole_test_functions_and_unused_imports_may_go(self) -> None:
        before = "import os\n\n\ndef test_a():\n    assert os\n\n\ndef test_b():\n    assert 1\n"
        after = "def test_b():\n    assert 1\n"

        assert deletion_only_refusal([self._delta(before, after)], []) == ""

    def test_a_deleted_helper_is_not_a_test(self) -> None:
        before = "def helper():\n    return 1\n\n\ndef test_a():\n    assert helper()\n"
        after = "def test_a():\n    assert helper()\n"

        assert "outside its test functions" in deletion_only_refusal([self._delta(before, after)], [])

    def test_a_trimmed_parametrize_row_is_an_edit_of_the_test(self) -> None:
        before = "import pytest\n\n\n@pytest.mark.parametrize('x', [1, 2])\ndef test_a(x):\n    assert x\n"
        after = "import pytest\n\n\n@pytest.mark.parametrize('x', [1])\ndef test_a(x):\n    assert x\n"

        assert "edits or adds test_a" in deletion_only_refusal([self._delta(before, after)], [])

    def test_an_import_the_push_adds_is_refused_even_when_no_line_is_counted_as_added(self) -> None:
        before = "def test_a():\n    assert 1\n"
        after = "import os\n\n\ndef test_a():\n    assert 1\n"

        assert deletion_only_refusal([self._delta(before, after)], []) == "tests/test_x.py adds an import"

    @pytest.mark.parametrize("path", ["/docs/generated/x.md", "./docs/generated/x.md"])
    def test_a_path_that_is_not_repository_relative_is_not_a_generated_doc(self, path: str) -> None:
        delta = FileDelta(
            path=path,
            old_path=path,
            new_file=False,
            renamed=False,
            added_lines=1,
            removed_lines=1,
            before="a",
            after="b",
        )

        assert "not a test module" in deletion_only_refusal([delta], [])

    def test_a_push_that_changes_nothing_has_nothing_to_carry(self) -> None:
        assert deletion_only_refusal([], []) == "the push changes no file"


_TEST_NAME_READERS = frozenset({"test_names", "test_fingerprints"})


def _guards_a_test_name_read_against_unparsable_source(node: ast.Try) -> bool:
    catches = any(isinstance(handler.type, ast.Name) and handler.type.id == "SyntaxError" for handler in node.handlers)
    calls = {
        call.func.id
        for statement in node.body
        for call in ast.walk(statement)
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
    }
    return catches and bool(calls & _TEST_NAME_READERS)


def test_what_a_test_module_that_does_not_parse_means_is_decided_in_the_known_places_only() -> None:
    guarding = [
        f"{path.relative_to(SRC_ROOT)}::{function.name}"
        for path in instance_sources()
        for function in ast.walk(ast.parse(path.read_text()))
        if isinstance(function, ast.FunctionDef)
        and any(
            isinstance(node, ast.Try) and _guards_a_test_name_read_against_unparsable_source(node)
            for node in ast.walk(function)
        )
    ]

    assert guarding == ["merge_gates/delta_carryover.py::_names_in", "merge_gates/resurrected_tests.py::_back"]
