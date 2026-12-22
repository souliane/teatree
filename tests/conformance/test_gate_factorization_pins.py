"""Pins the review-gate behaviour that the shared own-PR predicate and the shared blocking test must keep."""

import ast
from collections.abc import Callable
from dataclasses import dataclass
from itertools import product
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

import teatree
from teatree.agents.own_pr_review_head import prepare_own_pr_review_head
from teatree.agents.review_nit_policy import normalize_review_envelope
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.models import AutoReviewDispatch, PullRequest, Session, Task, TaskAttempt, Ticket
from teatree.core.models.auto_review_dispatch import LOOP_SCANNER_HOLDER
from teatree.core.models.finding_standard import BLOCKING_SEVERITIES, Finding
from teatree.core.models.review_target import ReviewTarget, review_target_for_task
from teatree.core.models.self_review import SelfReview
from teatree.core.models.usage_window_state import REVIEW_HELD_PREFIX
from teatree.merge_gates.merge_request_review_head import hold_or_arm_review
from teatree.utils.pr_ref import PrRef
from teatree.utils.url_slug import pr_ref_from_url
from tests.conformance._src_tree import parsed_file, python_files, walk_nodes

_NON_BLOCKING_WORDS = (
    "nit",
    "minor",
    "low",
    "medium",
    "moderate",
    "info",
    "informational",
    "note",
    "trivial",
    "suggestion",
)
_ODD_SEVERITIES = ("", "warning", "style", " HIGH ")
_SEVERITIES = (*sorted(BLOCKING_SEVERITIES), *_NON_BLOCKING_WORDS, *_ODD_SEVERITIES)
_KINDS = ("", "blocking", "nit", "note", "weird")
_KIND_AND_SEVERITY = [(kind, severity) for kind in _KINDS for severity in _SEVERITIES]


_LOW_WORDS = ("nit", "minor", "low", "info", "informational", "note", "trivial", "suggestion")


def _kind_of(kind: str, severity: str) -> str:
    word = severity.strip().lower()
    if word in BLOCKING_SEVERITIES:
        return "blocking"
    if kind in {"nit", "note"}:
        return kind
    return "note" if word in _LOW_WORDS else "blocking"


def _self_review_verdict(findings: list[dict[str, object]], *, verdict: str = "hold") -> str:
    review = SelfReview.from_result(1, {"review_verdict": {"verdict": verdict, "findings": findings}})
    assert review is not None
    return review.verdict


@pytest.mark.parametrize(("kind", "severity"), _KIND_AND_SEVERITY)
def test_a_finding_is_blocking_unless_its_severity_is_low_or_its_kind_says_nit_or_note(
    kind: str, severity: str
) -> None:
    assert Finding(severity=severity, summary="wording", kind=kind).kind == _kind_of(kind, severity)


@pytest.mark.parametrize(
    ("file", "severity", "kind"),
    [
        ("docs/guide.md", "medium", "blocking"),
        ("README.rst", "high", "blocking"),
        ("docs/guide.md", "critical", "blocking"),
        ("app.py", "medium", "blocking"),
        ("", "medium", "blocking"),
    ],
)
def test_a_finding_about_a_prose_file_never_blocks_unless_it_is_a_safety_finding(
    file: str, severity: str, kind: str
) -> None:
    finding = Finding(severity=severity, summary="wording", kind=kind, file=file)

    assert (finding.kind == "blocking") is (severity == "critical" or not file.endswith((".md", ".rst")))


def test_a_low_severity_finding_keeps_holding_when_the_system_gave_it_the_planning_basis() -> None:
    assert Finding(severity="low", summary="wording", kind="blocking", basis="planning").kind == "blocking"


@pytest.mark.parametrize(("kind", "severity"), _KIND_AND_SEVERITY)
def test_a_self_review_hold_lifts_exactly_when_no_finding_blocks(kind: str, severity: str) -> None:
    lifts = _kind_of(kind, severity) != "blocking"

    verdict = _self_review_verdict([{"severity": severity, "summary": "wording", "kind": kind}])

    assert verdict == ("merge_safe" if lifts else "hold")


@pytest.mark.parametrize("severity", ["", "warning", "style"])
@pytest.mark.parametrize("kind", ["nit", "note"])
def test_a_nit_or_note_with_an_unknown_severity_lifts_the_self_review_hold_and_the_envelope_hold_alike(
    kind: str, severity: str
) -> None:
    row = {"severity": severity, "summary": "wording", "kind": kind}

    envelope = normalize_review_envelope({"verdict": "hold", "findings": [row]})

    assert _self_review_verdict([row]) == "merge_safe"
    assert envelope["verdict"] == "merge_safe"


def test_a_hold_whose_only_finding_cites_the_unopened_merge_request_lifts() -> None:
    assert _self_review_verdict([{"severity": "high", "summary": "no merge request exists"}]) == "merge_safe"


@pytest.mark.parametrize("subject", ["mr_description", "commit_message"])
def test_a_blocking_finding_about_the_description_or_commit_message_lifts_the_self_review_hold(subject: str) -> None:
    row = {"severity": "high", "kind": "blocking", "subject": subject, "summary": "stale wording"}

    assert _self_review_verdict([row]) == "merge_safe"


def test_a_hold_without_findings_keeps_holding() -> None:
    assert _self_review_verdict([]) == "hold"


@pytest.mark.parametrize("verdict", ["merge_safe", "unverified"])
def test_a_verdict_other_than_hold_is_never_rewritten_by_its_findings(verdict: str) -> None:
    assert _self_review_verdict([{"severity": "high", "summary": "wrong result"}], verdict=verdict) == verdict


_FORGE_READ = "glab api projects/10001/merge_requests/90/closes_issues -> []"
_REAL_RUN = "pytest tests/test_app.py -> 1 failed"


@dataclass(frozen=True)
class _EnvelopeCase:
    subject: str
    severity: str
    kind: str
    file: str
    line: int
    reproduction: str
    verdict: str
    checks: str

    def label(self) -> str:
        parts = (
            self.subject,
            self.severity,
            self.kind or "nokind",
            self.file or "nofile",
            str(self.line),
            self.reproduction[:6] or "norepro",
            self.verdict,
            self.checks,
        )
        return "-".join(parts)

    def envelope(self) -> dict[str, object]:
        row = {
            "severity": self.severity,
            "kind": self.kind,
            "summary": "wording",
            "subject": self.subject,
            "file": self.file,
            "line": self.line,
            "reproduction": self.reproduction,
        }
        return {"verdict": self.verdict, "gh_verify_result": self.checks, "findings": [row]}

    def expected(self) -> tuple[str, str, str]:
        lifted = self.verdict == "hold" and self.checks == "green"
        return ("merge_safe" if lifted else self.verdict), "nit", "nit"


_ENVELOPE_CASES = [
    _EnvelopeCase(
        subject=subject,
        severity=severity,
        kind=kind,
        file=file,
        line=line,
        reproduction=reproduction,
        verdict=verdict,
        checks=checks,
    )
    for subject, (severity, kind), (file, line), reproduction, verdict, checks in product(
        ["mr_description", "commit_message"],
        [("high", ""), ("minor", "nit"), ("low", "note")],
        [("", 0), ("app.py", 0), ("", 12), ("app.py", 12)],
        ["", _FORGE_READ, _REAL_RUN],
        ["hold", "merge_safe"],
        ["green", "red"],
    )
]


@pytest.mark.parametrize("case", _ENVELOPE_CASES, ids=_EnvelopeCase.label)
def test_a_description_or_commit_message_finding_never_blocks(case: _EnvelopeCase) -> None:
    normalized = normalize_review_envelope(case.envelope())

    (finding,) = normalized["findings"]
    assert (normalized["verdict"], finding["kind"], finding["severity"]) == case.expected()


def test_a_demoted_description_finding_next_to_a_real_blocker_keeps_the_hold() -> None:
    findings = [
        {"severity": "high", "summary": "wording", "subject": "mr_description"},
        {"severity": "high", "summary": "wrong result", "file": "app.py", "line": 3},
    ]

    assert normalize_review_envelope({"verdict": "hold", "findings": findings})["verdict"] == "hold"


def test_a_code_finding_is_never_demoted_as_forge_text() -> None:
    envelope = {"verdict": "hold", "findings": [{"severity": "high", "summary": "wrong result"}]}

    normalized = normalize_review_envelope(envelope)

    assert normalized["verdict"] == "hold"
    assert normalized["findings"][0]["kind"] == "blocking"


def test_a_note_only_hold_lifts_like_a_nit_only_hold() -> None:
    envelope = {"verdict": "hold", "findings": [{"severity": "low", "kind": "note", "summary": "context"}]}

    assert normalize_review_envelope(envelope)["verdict"] == "merge_safe"


def test_an_envelope_without_a_findings_list_comes_back_untouched() -> None:
    envelope = {"verdict": "hold"}

    assert normalize_review_envelope(envelope) is envelope


_RESOLVER_HOME = "teatree/core/models/finding_standard.py"
#: Where a finding's blocking kind may be compared directly instead of asking `is_blocking`, and why.
_BLOCKING_KIND_COMPARISONS: dict[str, str] = {_RESOLVER_HOME: "the one resolver and the kind normaliser it reads"}
_MIN_FILES_READ = 500


def _is_blocking_kind_name(node: ast.expr) -> bool:
    return isinstance(node, ast.Attribute) and node.attr == "BLOCKING" and ast.unparse(node.value) == "FindingKind"


def _blocking_kind_comparisons(tree: ast.AST) -> list[int]:
    """Lines comparing something with the blocking kind, as the enum member or as a `.kind == "blocking"` literal."""
    lines: list[int] = []
    for node in walk_nodes(tree):
        if not isinstance(node, ast.Compare):
            continue
        operands = [node.left, *node.comparators]
        members = [member for operand in operands for member in ast.walk(operand)]
        names_the_enum = any(isinstance(member, ast.expr) and _is_blocking_kind_name(member) for member in members)
        reads_a_kind = any(isinstance(op, ast.Attribute) and op.attr == "kind" for op in operands)
        names_the_literal = any(isinstance(m, ast.Constant) and m.value == "blocking" for m in members)
        if names_the_enum or (reads_a_kind and names_the_literal):
            lines.append(node.lineno)
    return lines


def _blocking_kind_comparisons_in_source() -> tuple[int, dict[str, list[int]]]:
    roots = (Path(teatree.__file__).parent,)
    read = 0
    found: dict[str, list[int]] = {}
    for root in roots:
        for path in python_files(root):
            read += 1
            text = path.read_text()
            if "BLOCKING" not in text and "blocking" not in text:
                continue
            if lines := _blocking_kind_comparisons(ast.parse(text)):
                found[path.relative_to(root.parent).as_posix()] = lines
    return read, found


class TestOnlyTheResolverComparesTheBlockingKind:
    def test_every_blocking_kind_comparison_is_the_resolver_or_accounted_for(self) -> None:
        read, found = _blocking_kind_comparisons_in_source()

        assert read >= _MIN_FILES_READ, f"the walk only read {read} files, it is broken"
        assert _RESOLVER_HOME in found, "the walk no longer reaches the resolver, so the allow-list proves nothing"
        stray = {path: lines for path, lines in found.items() if path not in _BLOCKING_KIND_COMPARISONS}
        assert stray == {}, (
            "a blocking-kind comparison outside `finding_standard.is_blocking`: ask the resolver whether the "
            "finding holds, or add the file to `_BLOCKING_KIND_COMPARISONS` with the reason it cannot"
        )

    @pytest.mark.parametrize(
        "planted",
        [
            "point.kind == FindingKind.BLOCKING",
            'finding.kind == "blocking"',
            "finding.kind in {FindingKind.BLOCKING, FindingKind.NOTE}",
            "not any(f.kind == FindingKind.BLOCKING for f in findings)",
        ],
    )
    def test_a_planted_comparison_is_flagged(self, planted: str) -> None:
        assert _blocking_kind_comparisons(ast.parse(planted)) == [1]

    @pytest.mark.parametrize(
        "unrelated",
        [
            'status == "blocking"',
            "labels = {FindingKind.NIT: 'Nit: ', FindingKind.BLOCKING: 'Blocker: '}",
            "replace(finding, kind=FindingKind.BLOCKING)",
            "finding.kind == FindingKind.NIT",
        ],
    )
    def test_a_construction_or_an_unrelated_comparison_is_not_flagged(self, unrelated: str) -> None:
        assert _blocking_kind_comparisons(ast.parse(unrelated)) == []


_SEVERITY_VOCABULARY = frozenset(
    {"blocker", "blocking", "critical", "high", "major", "p0", "sev0", "minor", "low", "trivial", "info", "suggestion"}
)
_SEVERITY_RULE_NAMES = frozenset(
    {"BLOCKING_SEVERITIES", "LOW_SEVERITIES", "SAFETY_SEVERITIES", "PROSE_SUFFIXES", "SEVERITY_WORDS"}
)
_VOCABULARY_MODULE = "teatree.core.review.severity_words"
_VOCABULARY_HOME = "teatree/core/review/severity_words.py"
#: The vocabulary's one home, the resolver that binds its rule names, and the review label that reads its words.
_SEVERITY_HOMES = frozenset({_VOCABULARY_HOME, _RESOLVER_HOME, "teatree/core/review/nit_prefix.py"})


def _imported_modules(node: ast.ImportFrom) -> set[str]:
    return {node.module or "", *(f"{node.module}.{alias.name}" for alias in node.names)}


def _severity_rule_uses(tree: ast.AST) -> list[int]:
    """Lines naming the severity and prose rule's constants, or spelling the severity words as a collection."""
    lines: list[int] = []
    for node in walk_nodes(tree):
        names_a_constant = (
            (isinstance(node, ast.Name) and node.id in _SEVERITY_RULE_NAMES)
            or (isinstance(node, ast.alias) and node.name in _SEVERITY_RULE_NAMES)
            or (isinstance(node, ast.ImportFrom) and _VOCABULARY_MODULE in _imported_modules(node))
            or (isinstance(node, ast.Import) and any(alias.name == _VOCABULARY_MODULE for alias in node.names))
        ) or (
            isinstance(node, ast.Attribute)
            and (
                node.attr in _SEVERITY_RULE_NAMES
                or (node.attr in {"BLOCKER", "MAJOR"} and ast.unparse(node.value) == "Severity")
            )
        )
        words = (
            {el.value for el in node.elts if isinstance(el, ast.Constant) and isinstance(el.value, str)}
            if isinstance(node, ast.Set | ast.Tuple | ast.List)
            else set()
        )
        if names_a_constant or len(words & _SEVERITY_VOCABULARY) >= 3:
            lines.append(node.lineno)
    return lines


class TestTheSeverityAndProseRuleHasOneHome:
    def test_only_the_severity_homes_name_or_spell_the_rule(self) -> None:
        roots = (Path(teatree.__file__).parent,)
        found = {
            path.relative_to(root.parent).as_posix(): lines
            for root in roots
            for path in python_files(root)
            if (lines := _severity_rule_uses(parsed_file(path)))
        }

        assert {_VOCABULARY_HOME, _RESOLVER_HOME} <= found.keys(), (
            "the walk no longer reaches the homes, it proves nothing"
        )
        assert {path: lines for path, lines in found.items() if path not in _SEVERITY_HOMES} == {}

    @pytest.mark.parametrize(
        "planted",
        [
            "x = BLOCKING_SEVERITIES",
            "from a import LOW_SEVERITIES",
            "severity in {Severity.BLOCKER, Severity.MAJOR}",
            'WORDS = frozenset({"blocker", "major", "high"})',
            'if severity in ("critical", "high", "major"): ...',
            "from teatree.core.review.severity_words import LOW",
            "from teatree.core.review import severity_words",
            "import teatree.core.review.severity_words",
            "x = SEVERITY_WORDS",
        ],
    )
    def test_a_planted_second_copy_is_flagged(self, planted: str) -> None:
        assert _severity_rule_uses(ast.parse(planted))

    @pytest.mark.parametrize(
        "unrelated",
        [
            'severity = "high"',
            'ROLES = {"blocker", "owner"}',
            "x = Severity.NIT",
            "from teatree.core.review import nit_prefix",
        ],
    )
    def test_an_unrelated_use_of_a_severity_word_is_not_flagged(self, unrelated: str) -> None:
        assert not _severity_rule_uses(ast.parse(unrelated))


_SLUG = "example-group/tooling/example-factory"
_PR_ID = 7
_MR_URL = f"https://gitlab.com/{_SLUG}/-/merge_requests/{_PR_ID}"
_ISSUE_URL = f"https://gitlab.com/{_SLUG}/-/work_items/50"
_HEAD = "a" * 40


@pytest.mark.usefixtures("cold_config_store")
class _OwnPullRequestFixtures(TestCase):
    def setUp(self) -> None:
        for_ref = patch.object(CodeHostQuery, "for_ref", side_effect=RuntimeError("forge down"))
        self.for_ref = for_ref.start()
        self.addCleanup(for_ref.stop)

    @staticmethod
    def _task(
        *, role: str = Ticket.Role.AUTHOR, issue_url: str = _MR_URL, extra: dict[str, object] | None = None
    ) -> Task:
        ticket = Ticket.objects.create(issue_url=issue_url, overlay="t3-teatree", role=role, extra=extra or {})
        session = Session.objects.create(ticket=ticket, agent_id="reviewing")
        return Task.objects.create(ticket=ticket, session=session, phase="reviewing")

    @staticmethod
    def _record_live_pull_request(task: Task, url: str = _MR_URL, iid: str = str(_PR_ID)) -> None:
        PullRequest.objects.create(ticket=task.ticket, overlay="t3-teatree", url=url, repo=_SLUG, iid=iid)

    @staticmethod
    def _dispatch(task: Task) -> None:
        AutoReviewDispatch.objects.create(task=task, slug=_SLUG, pr_id=_PR_ID, head_sha=_HEAD, pr_url=_MR_URL)


@dataclass(frozen=True)
class _Asked:
    result: TaskAttempt | None
    refs: list[PrRef]


class TestTheTwoOwnPullRequestArmersAskTheSameQuestion(_OwnPullRequestFixtures):
    def _asked_by_each_armer(self, build_task: Callable[[], Task], phase: str = "reviewing") -> dict[str, _Asked]:
        task = build_task()
        asked: dict[str, _Asked] = {}
        for name, armer in (("overlay", hold_or_arm_review), ("core", prepare_own_pr_review_head)):
            self.for_ref.reset_mock()
            result = armer(task, phase=phase)
            asked[name] = _Asked(result, [call.args[0] for call in self.for_ref.call_args_list])
        return asked

    def test_an_author_ticket_whose_issue_is_the_merge_request_reads_that_merge_request(self) -> None:
        asked = self._asked_by_each_armer(self._task)

        expected_ref = pr_ref_from_url(_MR_URL)
        assert expected_ref == PrRef(slug=_SLUG, pr_id=_PR_ID, host_kind="gitlab")
        assert asked["core"].refs == asked["overlay"].refs == [expected_ref]
        assert asked["overlay"].result is None
        assert asked["core"].result.error.startswith(REVIEW_HELD_PREFIX)

    def _assert_neither_armer_reads_the_forge(self, build_task: Callable[[], Task], phase: str = "reviewing") -> None:
        asked = self._asked_by_each_armer(build_task, phase)

        assert asked == {"core": _Asked(None, []), "overlay": _Asked(None, [])}

    def test_an_issue_anchored_author_ticket_with_one_live_pull_request_is_not_armed(self) -> None:
        def build() -> Task:
            task = self._task(issue_url=_ISSUE_URL)
            self._record_live_pull_request(task)
            return task

        self._assert_neither_armer_reads_the_forge(build)

    def test_the_e2e_reviewing_phase_is_not_armed(self) -> None:
        self._assert_neither_armer_reads_the_forge(self._task, phase="e2e_reviewing")

    def test_a_phase_that_returns_no_verdict_is_not_armed(self) -> None:
        self._assert_neither_armer_reads_the_forge(self._task, phase="coding")

    def test_a_reviewer_ticket_is_not_armed(self) -> None:
        self._assert_neither_armer_reads_the_forge(lambda: self._task(role=Ticket.Role.REVIEWER))

    def test_a_task_with_an_auto_review_dispatch_is_not_armed(self) -> None:
        def build() -> Task:
            task = self._task()
            self._dispatch(task)
            return task

        self._assert_neither_armer_reads_the_forge(build)

    def test_a_ticket_that_names_no_pull_request_is_not_armed(self) -> None:
        self._assert_neither_armer_reads_the_forge(lambda: self._task(issue_url=""))


class TestTheResolverKeepsItsRecordedPullRequestFallback(_OwnPullRequestFixtures):
    def test_an_author_ticket_on_the_merge_request_resolves_it_without_a_head(self) -> None:
        assert review_target_for_task(self._task()) == ReviewTarget(
            slug=_SLUG, pr_id=_PR_ID, head_sha="", claim_head_sha="", host_kind="gitlab", pr_url=_MR_URL
        )

    def test_an_issue_anchored_ticket_with_one_live_pull_request_binds_the_live_head(self) -> None:
        task = self._task(issue_url=_ISSUE_URL)
        self._record_live_pull_request(task)

        assert review_target_for_task(task) == ReviewTarget(
            slug=_SLUG,
            pr_id=_PR_ID,
            head_sha="",
            claim_head_sha="",
            host_kind="gitlab",
            bind_live_head=True,
            pr_url=_MR_URL,
        )

    def test_an_issue_anchored_ticket_with_two_live_pull_requests_resolves_none(self) -> None:
        task = self._task(issue_url=_ISSUE_URL)
        self._record_live_pull_request(task)
        self._record_live_pull_request(task, url=f"https://gitlab.com/{_SLUG}/-/merge_requests/8", iid="8")

        assert review_target_for_task(task) is None

    def test_a_reviewer_ticket_resolves_the_head_a_reviewer_stamped(self) -> None:
        task = self._task(role=Ticket.Role.REVIEWER, extra={"reviewed_sha": _HEAD})

        assert review_target_for_task(task) == ReviewTarget(
            slug=_SLUG, pr_id=_PR_ID, head_sha=_HEAD, claim_head_sha=_HEAD, host_kind="gitlab", pr_url=_MR_URL
        )

    def test_a_task_with_an_auto_review_dispatch_resolves_the_dispatched_head(self) -> None:
        task = self._task()
        self._dispatch(task)

        assert review_target_for_task(task) == ReviewTarget(
            slug=_SLUG,
            pr_id=_PR_ID,
            head_sha=_HEAD,
            claim_head_sha=_HEAD,
            host_kind="gitlab",
            lock_holder=LOOP_SCANNER_HOLDER,
            armed_by=AutoReviewDispatch,
            pr_url=_MR_URL,
        )

    def test_a_ticket_that_names_no_pull_request_resolves_none(self) -> None:
        assert review_target_for_task(self._task(issue_url="")) is None
