"""A dream pass asks before it makes work: one digest card of its new lessons, and only an applied one queues."""

import json
from datetime import timedelta
from pathlib import Path

import pytest
from django.test import TestCase
from django.utils import timezone

import teatree
from teatree.core import owner_question_message
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models import ConsolidatedMemory, PullRequest
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.dream_gap_ledger import pending_entries, queue_pending
from teatree.core.models.ticket import Ticket
from teatree.loops.dream import batch_promote as bp
from teatree.loops.dream import lesson_digest, retro_finding
from teatree.loops.dream.umbrella_ledger import GapSpec, gap_title
from teatree.types import AdminCardKind

UMBRELLA = "https://github.com/souliane/teatree/issues/2663"
SRC = Path(teatree.__file__).parent
pytestmark = pytest.mark.dream_approval


def _lesson(key: str) -> GapSpec:
    row = ConsolidatedMemory.record_cluster(
        cluster_key=key,
        rule=f"Always read the {key} file before changing it.",
        source_files=[],
        member_count=1,
        max_member_weight=1,
        is_binding=False,
    )
    if row.disposition == ConsolidatedMemory.Disposition.UNTRIAGED:
        row.classify_core_gap()
    return GapSpec(gap_key=key, title=f"Workflow gap: read the {key} file first", cluster_key=key)


def _pass(*keys: str) -> bp.BatchOutcome:
    return bp.promote_batch(umbrella_url=UMBRELLA, batch=bp.PromotionBatch(pending=[_lesson(key) for key in keys]))


def _digests() -> list[DeferredQuestion]:
    return list(DeferredQuestion.objects.filter(dedupe_marker__startswith=AdminCardKind.DREAM_LESSON).order_by("pk"))


def _answer(row: DeferredQuestion, text: str) -> None:
    assert row.apply_answer(text, resolved_via=DeferredQuestion.ResolvedVia.SLACK) is not None
    row.refresh_from_db()
    assert lesson_digest.apply_answer(row)


def _a_day_later() -> None:
    DeferredQuestion.objects.update(created_at=timezone.now() - timedelta(days=1))


def _dispositions() -> dict[str, str]:
    return dict(ConsolidatedMemory.objects.values_list("cluster_key", "disposition"))


class TestTheDreamAsksBeforeItMakesWork(TestCase):
    def setUp(self) -> None:
        self.umbrella = Ticket.objects.create(issue_url=UMBRELLA, overlay="t3-teatree")

    def _queued(self) -> list[str]:
        self.umbrella.refresh_from_db()
        return [entry["gap_key"] for entry in pending_entries(self.umbrella)]

    def test_a_pass_with_new_lessons_raises_one_digest_card_and_queues_nothing(self) -> None:
        outcome = _pass("alpha", "beta")

        [card] = _digests()
        assert outcome.queued is False
        assert self._queued() == []
        assert card.audience == DeferredQuestion.Audience.ADMIN_QUESTION
        assert [option["label"] for option in json.loads(card.options_json)] == ["apply", "skip", "edit"]
        assert set(_dispositions().values()) == {ConsolidatedMemory.Disposition.CORE_GAP_NEEDS_TICKET}

    def test_the_digest_card_quotes_each_lesson_title_in_full(self) -> None:
        _pass("alpha", "beta")

        [card] = _digests()
        assert card.evidence["quoted"] == (
            "1. Workflow gap: Always read the alpha file before changing it. "
            "2. Workflow gap: Always read the beta file before changing it."
        )

    def test_a_later_pass_over_the_same_lessons_raises_no_second_card(self) -> None:
        _pass("alpha", "beta")
        _pass("alpha", "beta")

        assert len(_digests()) == 1

    def test_apply_queues_each_listed_lesson_under_the_umbrella(self) -> None:
        _pass("alpha", "beta")

        _answer(_digests()[0], "apply")

        assert sorted(self._queued()) == ["alpha", "beta"]
        assert set(_dispositions().values()) == {ConsolidatedMemory.Disposition.TICKETED}

    def test_skip_keeps_the_lessons_out_of_work_and_out_of_later_digests(self) -> None:
        _pass("alpha")

        _answer(_digests()[0], "skip")
        _pass("alpha")

        assert self._queued() == []
        assert len(_digests()) == 1
        assert _dispositions() == {"alpha": ConsolidatedMemory.Disposition.USER_SPECIFIC_KEEP}

    def test_a_reply_that_names_no_option_makes_no_rule_and_asks_again(self) -> None:
        _pass("alpha")

        _answer(_digests()[0], "yes")

        first, again = _digests()
        assert self._queued() == []
        assert _dispositions() == {"alpha": ConsolidatedMemory.Disposition.CORE_GAP_NEEDS_TICKET}
        assert again.is_pending
        assert again.options_json == first.options_json
        assert lesson_digest.listed(again) == lesson_digest.listed(first)

        _answer(again, "apply")

        assert self._queued() == ["alpha"]

    def test_an_admins_wording_card_queues_a_rule_that_points_at_the_card_keeping_their_words(self) -> None:
        _pass("alpha")
        _answer(_digests()[0], "edit")
        wording_card = _digests()[1]
        words = "Read the whole module, not only the file, before changing it."

        _answer(wording_card, words)

        [queued] = self._queued()
        rule = ConsolidatedMemory.objects.get(cluster_key=queued)
        wording_card.refresh_from_db()
        assert rule.rule == f"Apply the rule an admin wrote on question {wording_card.pk}."
        assert rule.verified_citation == f"question {wording_card.pk}"
        assert wording_card.answer_text == words
        assert _dispositions()["alpha"] == ConsolidatedMemory.Disposition.USER_SPECIFIC_KEEP

    def test_a_tap_on_edit_asks_for_the_wording_and_changes_nothing_yet(self) -> None:
        _pass("alpha")

        _answer(_digests()[0], "edit")

        _first, second = _digests()
        assert second.is_pending
        assert not second.options_json
        assert self._queued() == []
        assert _dispositions() == {"alpha": ConsolidatedMemory.Disposition.CORE_GAP_NEEDS_TICKET}

    def test_a_digest_lists_at_most_eight_lessons_and_the_rest_wait_for_the_next_one(self) -> None:
        keys = [f"lesson{number}" for number in range(11)]

        for _ in range(4):
            _pass(*keys)
            _a_day_later()

        sizes = [len(lesson_digest.listed(card)) for card in _digests()]
        assert sum(sizes) == 11
        assert all(1 <= size <= lesson_digest.MAX_LESSONS for size in sizes)
        assert len(sizes) > 1

    def test_the_card_links_the_dream_umbrella(self) -> None:
        _pass("alpha")

        [card] = _digests()
        assert card.evidence["about"]["url"] == UMBRELLA

    def test_the_same_lesson_text_under_a_new_gap_key_is_not_asked_again(self) -> None:
        _pass("alpha")
        _a_day_later()
        again = GapSpec(gap_key="alpha-again", title=lesson_digest.listed(_digests()[0])[0].title, cluster_key="alpha")

        bp.promote_batch(umbrella_url=UMBRELLA, batch=bp.PromotionBatch(pending=[again]))

        assert len(_digests()) == 1

    def test_a_changed_text_under_an_answered_cluster_raises_a_new_card(self) -> None:
        _pass("alpha")
        _answer(_digests()[0], "apply")
        _a_day_later()
        changed = GapSpec(
            gap_key="alpha-again", title="Workflow gap: read alpha and its tests first", cluster_key="alpha"
        )

        bp.promote_batch(umbrella_url=UMBRELLA, batch=bp.PromotionBatch(pending=[changed]))

        assert len(_digests()) == 2
        assert self._queued() == ["alpha"]

    def test_two_passes_on_one_day_raise_one_card(self) -> None:
        _pass("alpha")
        _pass("beta")

        assert len(_digests()) == 1
        _a_day_later()
        _pass("beta")
        assert len(_digests()) == 2


def test_one_function_queues_dream_lessons_and_the_overlay_applies_the_digest_answer() -> None:
    writers = sorted(
        str(path.relative_to(SRC)) for path in SRC.rglob("*.py") if "queue_pending(" in path.read_text(encoding="utf-8")
    )
    assert writers == [
        "core/models/dream_gap_ledger.py",
        "loops/dream/batch_promote.py",
        "loops/dream/binding_reconcile.py",
    ]
    for writer in writers[1:]:
        assert "lesson_digest.cleared(" in (SRC / writer).read_text(encoding="utf-8"), writer
    assert "AdminCardKind.DREAM_LESSON" in (SRC / "seam_default/runtime_facet.py").read_text(encoding="utf-8")


#: Two lessons longer than a title.
LABEL_LESSON = (
    "The label printer must honour the pause list the way the shelf scanner does: a reprint that names a paused label "
    "puts back a label the shop paused, and the reprint screen cannot read the pause list "
    "to avoid it."
)
RECOUNT_LESSON = (
    "Do not start a second stock count for a shelf that already carries a recorded count when no parcel, order "
    "or note has changed since; send the shelf to the pending question instead."
)


class TestTheCardReadsEachLessonInFull(TestCase):
    def setUp(self) -> None:
        Ticket.objects.create(issue_url=UMBRELLA, overlay="t3-teatree")

    def _gap(self, key: str, rule: str) -> GapSpec:
        ConsolidatedMemory.record_cluster(
            cluster_key=key, rule=rule, source_files=[], member_count=1, max_member_weight=1, is_binding=False
        )
        return GapSpec(gap_key=key, title=gap_title("Workflow gap (retro finding)", rule), cluster_key=key)

    def test_a_card_shows_each_lesson_whole_after_its_kind(self) -> None:
        gaps = [self._gap("label", LABEL_LESSON), self._gap("recount", RECOUNT_LESSON)]

        bp.promote_batch(umbrella_url=UMBRELLA, batch=bp.PromotionBatch(pending=gaps))

        [card] = _digests()
        assert card.evidence["quoted"] == (
            f"1. Workflow gap (retro finding): {LABEL_LESSON} 2. Workflow gap (retro finding): {RECOUNT_LESSON}"
        )

    def test_a_lesson_of_two_sentences_is_read_from_its_rule_not_its_title(self) -> None:
        rule = "A coder must read the whole module first. Otherwise a fix lands in the wrong place."

        bp.promote_batch(umbrella_url=UMBRELLA, batch=bp.PromotionBatch(pending=[self._gap("two", rule)]))

        [card] = _digests()
        assert card.evidence["quoted"] == (
            f"1. Workflow gap (retro finding), in short: A coder must read the whole module first. In full: {rule}"
        )


#: A lesson whose first words say little.
LATE_LESSON = (
    "In an evening shift the clerk answered the question card on a paper note instead of the thread the "
    "card was posted in, so the answer never reached the card and the shop asked the same question again."
)
#: A lesson longer than one Slack section block holds.
SLACK_SECTION_CHARS = 3000
OVER_A_BLOCK = " ".join(
    f"Step {n} of the recovery must re-read the ledger row before it writes, or a stale copy wins." for n in range(40)
)
SLACK_MAX_BLOCKS = 50


def _shown_quote(row: DeferredQuestion) -> str:
    blocks = owner_question_message.render_blocks(row)
    sections = [block["text"]["text"] for block in blocks if block["type"] == "section"]
    assert all(len(text) <= SLACK_SECTION_CHARS for text in sections), [len(text) for text in sections]
    assert len(blocks) <= SLACK_MAX_BLOCKS
    return " ".join(text.removeprefix("> ") for text in sections if text.startswith("> "))


class TestALongLessonIsShownWhole(TestCase):
    def setUp(self) -> None:
        Ticket.objects.create(issue_url=UMBRELLA, overlay="t3-teatree")

    def _gap(self, key: str, rule: str) -> GapSpec:
        ConsolidatedMemory.record_cluster(
            cluster_key=key, rule=rule, source_files=[], member_count=1, max_member_weight=1, is_binding=False
        )
        return GapSpec(gap_key=key, title=gap_title("Workflow gap (retro finding)", rule), cluster_key=key)

    def _card(self, *rules: str) -> DeferredQuestion:
        gaps = [self._gap(f"long{n}", rule) for n, rule in enumerate(rules)]
        bp.promote_batch(umbrella_url=UMBRELLA, batch=bp.PromotionBatch(pending=gaps))
        [card] = _digests()
        return card

    def test_a_card_shows_the_lesson_past_its_first_words(self) -> None:
        card = self._card(LATE_LESSON)

        assert card.evidence["quoted"] == f"1. Workflow gap (retro finding): {LATE_LESSON}"
        assert _shown_quote(card).split() == card.evidence["quoted"].split()

    def test_a_lesson_longer_than_a_slack_block_is_posted_whole_across_blocks(self) -> None:
        card = self._card(OVER_A_BLOCK)

        assert _shown_quote(card).split() == card.evidence["quoted"].split()
        assert f"In full: {OVER_A_BLOCK}" in card.evidence["quoted"]

    def test_eight_long_lessons_all_reach_the_card_inside_slack_limits(self) -> None:
        rules = [f"{LATE_LESSON} {LABEL_LESSON} Lesson {n} ends here." for n in range(8)]

        card = self._card(*rules)

        shown = " ".join(_shown_quote(card).split())
        assert shown == card.evidence["quoted"]
        assert all(f"{n}. Workflow gap (retro finding), in short:" in shown for n in range(1, 9))
        assert all(f"In full: {rule}" in shown for rule in rules)


FACTORY = "https://gitlab.com/example-group/tooling/example-factory"
FACTORY_UMBRELLA = f"{FACTORY}/-/work_items/76"
SMOKE_ISSUE = f"{FACTORY}/-/issues/31"
SMOKE_MR = f"{FACTORY}/-/merge_requests/75"
#: Three lessons of one smoke run, each with the place it was found.
ROW_LESSON = (
    "A smoke row may be assigned only to a phase whose tools can write the checkout; the self-review row is filled by "
    "the follow-up once the review is recorded, never left to the reviewing run."
)
ROW_CITATION = "Ticket 31: the plan gave row self-review to the reviewing run, which cannot write files."
KEYWORD_LESSON = (
    "A smoke check that wants the closing keyword in the merge request description must agree with the setting that "
    "writes it: while the setting is off, Closes #N becomes Relates to #N and the check can never pass; either turn "
    "the setting on for that repository or drop the clause from the check."
)
KEYWORD_CITATION = (
    "Ticket 31 shipping task 5: with the setting off, the commit body's Closes #31 became Relates to #31 in the "
    "description."
)
EVIDENCE_LESSON = (
    "Smoke rows whose evidence only exists after the merge request opens (its link, its pipeline state) cannot be "
    "written by the shipping run into the rubric file: the run opens the merge request on the last commit and "
    "never pushes again. Assign those rows to the worker's after-merge follow-up instead of the "
    "shipping run."
)
EVIDENCE_CITATION = (
    "Ticket 31 shipping task 5: the run stopped at the recorded merge request before any push, so the ci row stays "
    "not testable yet in the merged file."
)
FOLLOWUP = "src/teatree/smoke/smoke_followup.py"


class TestTheLessonCardExplainsItself(TestCase):
    def setUp(self) -> None:
        self.umbrella = Ticket.objects.create(issue_url=FACTORY_UMBRELLA, overlay="t3-teatree")
        smoke = Ticket.objects.create(
            issue_url=SMOKE_ISSUE,
            overlay="t3-teatree",
            extra={"issue_title": "Factory smoke test: smoke-box"},
        )
        PullRequest.objects.create(
            ticket=smoke,
            repo="example-group/tooling/example-factory",
            iid="75",
            url=SMOKE_MR,
            state="merged",
        )

    def _found(self, rule: str, citation: str, destination: str) -> DeferredQuestion:
        retro_finding.record_finding(rule=rule, citation=citation, destination=destination)
        gap = retro_finding.finding_gap(rule)
        bp.promote_batch(umbrella_url=FACTORY_UMBRELLA, batch=bp.PromotionBatch(pending=[gap]))
        return _digests()[-1]

    def _with_a_cut_title(self, row: DeferredQuestion, rule: str) -> None:
        cut = f"Workflow gap (retro finding): {rule[:60].rstrip()}"
        [lesson] = row.evidence[lesson_digest.LESSONS_KEY]
        row.evidence |= {"quoted": f"1. {cut}", lesson_digest.LESSONS_KEY: [lesson | {"title": cut}]}
        row.save(update_fields=["evidence"])

    def _options(self, row: DeferredQuestion) -> dict[str, str]:
        return {option["label"]: option["description"] for option in json.loads(row.options_json)}

    def test_a_card_asked_again_after_more_details_shows_the_whole_lesson_not_the_old_cut(self) -> None:
        first = self._found(KEYWORD_LESSON, KEYWORD_CITATION, "src/teatree/smoke/smoke_ticket.py")
        self._with_a_cut_title(first, KEYWORD_LESSON)

        _answer(first, "more details")

        again = _digests()[-1]
        assert again.pk != first.pk
        assert again.is_pending
        assert KEYWORD_LESSON in again.evidence["quoted"]
        assert " ".join(KEYWORD_LESSON.split()) in " ".join(_shown_quote(again).split())

    def test_the_card_says_in_short_what_the_problem_is_then_quotes_the_whole_lesson(self) -> None:
        card = self._found(EVIDENCE_LESSON, EVIDENCE_CITATION, FOLLOWUP)

        quoted = card.evidence["quoted"]
        assert quoted.startswith("1. Workflow gap (retro finding), in short: Smoke rows whose evidence only exists")
        assert quoted.index("in short:") < quoted.index(f"In full: {EVIDENCE_LESSON}")

    def test_the_card_names_the_run_and_the_merge_request_the_lesson_came_from(self) -> None:
        card = self._found(EVIDENCE_LESSON, EVIDENCE_CITATION, FOLLOWUP)

        assert f"Found in: {EVIDENCE_CITATION}" in card.evidence["quoted"]
        assert f"Fix goes in: {FOLLOWUP}" in card.evidence["quoted"]
        links = {url: label for label, url in card.evidence["links"]}
        assert "Factory smoke test" in links[SMOKE_ISSUE]
        assert links[SMOKE_MR] == "merge request 75 (merged)"
        assert f"<{SMOKE_ISSUE}|" in owner_question_message.render_text(card)

    def test_a_reference_two_repositories_share_is_not_linked(self) -> None:
        Ticket.objects.create(issue_url="https://gitlab.com/example-group/other/-/issues/31", overlay="t3-teatree")

        card = self._found(EVIDENCE_LESSON, EVIDENCE_CITATION, FOLLOWUP)

        assert [url for _label, url in card.evidence.get("links", [])] == []

    def test_each_option_says_what_it_really_does(self) -> None:
        card = self._found(EVIDENCE_LESSON, EVIDENCE_CITATION, FOLLOWUP)

        options = self._options(card)
        assert "waiting list" in options["apply"]
        assert "folds it into an open issue" in options["apply"]
        assert "nothing is built" in options["apply"]
        assert "not asked again" in options["skip"]
        assert "pointer to your card" in options["edit"]

    def test_a_lesson_that_cites_a_real_failure_recommends_apply_and_says_why(self) -> None:
        card = self._found(EVIDENCE_LESSON, EVIDENCE_CITATION, FOLLOWUP)

        first_option = json.loads(card.options_json)[0]
        assert first_option == {**first_option, "label": "apply", "recommended": True}
        assert any("cites what went wrong" in fact for fact in card.evidence["checked"])

    def test_a_lesson_already_waiting_for_work_recommends_skip_when_asked_again(self) -> None:
        card = self._found(EVIDENCE_LESSON, EVIDENCE_CITATION, FOLLOWUP)
        queue_pending(self.umbrella, [{"gap_key": lesson_digest.listed(card)[0].gap_key, "title": "x"}])

        _answer(card, "more details")

        again = _digests()[-1]
        assert json.loads(again.options_json)[0]["label"] == "skip"
        assert any("already waiting" in fact for fact in again.evidence["checked"])

    def test_a_lesson_from_the_same_run_and_code_as_an_open_card_names_that_card(self) -> None:
        earlier = self._found(ROW_LESSON, ROW_CITATION, FOLLOWUP)
        _a_day_later()

        later = self._found(EVIDENCE_LESSON, EVIDENCE_CITATION, FOLLOWUP)

        assert later.pk != earlier.pk
        assert f"question {earlier.pk}" in later.evidence["quoted"]

    def test_every_card_passes_the_card_checks_with_its_quote_on_it(self) -> None:
        cards = [self._found(ROW_LESSON, ROW_CITATION, FOLLOWUP)]
        _a_day_later()
        cards.append(self._found(KEYWORD_LESSON, KEYWORD_CITATION, "src/teatree/smoke/smoke_ticket.py"))
        _a_day_later()
        cards.append(self._found(EVIDENCE_LESSON, EVIDENCE_CITATION, FOLLOWUP))

        for row in cards:
            card = QuestionCard.from_row(row.evidence, row.options_json)
            assert card is not None
            assert card.quoted
            assert card.problems(row.question) == []

    def test_a_lesson_naming_many_runs_keeps_its_quote_when_their_links_do_not_fit(self) -> None:
        runs = []
        for number in range(901, 909):
            ticket = Ticket.objects.create(
                issue_url=f"{FACTORY}/-/issues/{number}",
                overlay="t3-teatree",
                extra={"issue_title": f"Smoke run {number}"},
            )
            PullRequest.objects.create(
                ticket=ticket, repo="x", iid=str(number + 100), url=f"{FACTORY}/-/merge_requests/{number + 100}"
            )
            runs.append(f"Ticket {number}")

        card = self._found(EVIDENCE_LESSON, f"{', '.join(runs)}: each run left the ci row not testable yet.", FOLLOWUP)

        assert f"In full: {EVIDENCE_LESSON}" in card.evidence["quoted"]
        assert QuestionCard.from_row(card.evidence, card.options_json).problems(card.question) == []
