"""``t3 <overlay> decision_model compare`` asks the language model, the decision model or both about a file of cases.

Each line of the cases file is one JSON object: a ``kind`` of :data:`QUESTIONS` (``option`` by default), the
fields its builder reads, and an optional ``gold`` answer label. A case's text reaches the decision model only when it
names its chat ``sender`` (an admin) or the ``repositories`` it came from (all in the owner's namespace). ``replay``
asks the decision model alone again about every answered card and owner message the factory recorded. ``evaluate``
asks it about the committed cases of every kind, built by the views the sites build. Nothing is recorded: the
printout, counts only, is the result.
"""

import json
import math
import time
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Any

import typer
from django.core.management.base import CommandError
from django_typer.management import TyperCommand, command, initialize

from teatree.agents.decision import (
    KINDS,
    UNCLEAR,
    Backend,
    Kind,
    ModelView,
    Writer,
    ask_model,
    configured_backend,
    milliseconds_since,
)
from teatree.agents.decision_context import written_by
from teatree.agents.judge import Question, language_model_answer
from teatree.agents.one_shot import OneShotError
from teatree.agents.rule_questions import (
    RuleViews,
    criterion_view,
    event_view,
    failure_view,
    merge_order_view,
    on_behalf_view,
    standing_view,
    ticket_kind_view,
)
from teatree.agents.ticket_assessing_phase_block import given_facts
from teatree.agents.ticket_wanted import wanted_question
from teatree.agents.work_disposition_investigation import disposition_question
from teatree.core.intake.ticket_assessment_facts import PEERS_KEY
from teatree.core.modelkit.card_option import CardOption
from teatree.core.models import IncomingEvent
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.review.outbound_wording import machinery_marked
from teatree.llm.credentials import CredentialError
from teatree.loop.inbound_reading import intent_question
from teatree.merge_gates.e2e_need_assessor import changes_prompt, need_question
from teatree.ops.management.decision_replay import LivePair, ReplayCorpus, Scored, Tally, read_labels
from teatree.ops.models import Operator
from teatree.owner_asks.option_reading import UnusableAnswerError, option_question, settles_question


class Via(StrEnum):
    LLM = "llm"
    MODEL = "model"
    BOTH = "both"


@dataclass(frozen=True, slots=True)
class Answer:
    label: str | None = None
    milliseconds: int | None = None
    error: str = ""
    probabilities: dict[str, float] = field(default_factory=dict)
    confidence: float | None = None
    decides: bool = False
    input_tokens: int | None = None

    def scored(self, *, half: int) -> Scored | None:
        """``None`` for a failed answer; ``right`` and ``none_expected`` are filled in against a reference."""
        if self.error:
            return None
        probability = self.probabilities.get(self.label or "", 0.0)
        return Scored(
            self.confidence or 0.0,
            probability,
            right=False,
            unclear=self.label == UNCLEAR,
            half=half,
            label=self.label or "",
            milliseconds=self.milliseconds,
            input_tokens=self.input_tokens,
        )

    def shown(self) -> str:
        if self.error:
            return f"error {self.error}"
        return f"{self.label or 'none'} {self.milliseconds} ms"


@dataclass(frozen=True, slots=True)
class Outcome:
    kind: Kind
    gold: str | None
    llm: Answer | None
    model: Answer | None


def _option(case: Mapping[str, Any]) -> Question:
    options = tuple(
        CardOption(raw["label"], raw.get("description", ""), recommended=bool(raw.get("recommended")))
        for raw in case["options"]
    )
    return option_question(DeferredQuestion(question=case["question"]), options, case["reply"])


def _from(case: Mapping[str, Any]) -> Writer:
    return written_by(repositories=case.get("repositories", ()))


#: One builder per kind the decision model is asked, shared with the conformance test that checks it against KINDS.
QUESTIONS: Mapping[Kind, Callable[[Mapping[str, Any]], Question]] = MappingProxyType(
    {
        Kind.OPTION: _option,
        Kind.SETTLES: lambda case: settles_question(DeferredQuestion(question=case["question"]), case["reply"]),
        Kind.INTENT: lambda case: intent_question(case["reply"], writer=written_by(sender=case.get("sender", ""))),
        Kind.TICKET_WANTED: lambda case: wanted_question(case["facts"], writer=_from(case)),
        Kind.E2E_NEED: lambda case: need_question(changes_prompt(case["changes"]), writer=_from(case)),
        Kind.WORK_DISPOSITION: lambda case: disposition_question(case["evidence"], writer=_from(case)),
    }
)


@dataclass(frozen=True, slots=True)
class Origin:
    """Where an evaluated case's text is taken to come from: a repository of the owner's, and an admin's chat id."""

    repository: str
    sender: str

    @property
    def writer(self) -> Writer:
        return written_by(repositories=[self.repository])

    @property
    def speaker(self) -> Writer:
        return written_by(sender=self.sender)

    def cases(self, files: list[Path]) -> list[tuple[Kind, frozenset[str], ModelView]]:
        """Every case in *files* with its gold answers and its view, all read before any is asked."""
        read: list[tuple[Kind, frozenset[str], ModelView]] = []
        for path in files:
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if not line.strip():
                    continue
                try:
                    case = json.loads(line)
                    gold = case["gold"]
                    read.append(
                        (Kind(case["kind"]), frozenset([gold] if isinstance(gold, str) else gold), self.view(case))
                    )
                except (ValueError, KeyError, TypeError) as unreadable:
                    msg = f"{path.name}:{number} is not a readable case: {type(unreadable).__name__} {unreadable}"
                    raise CommandError(msg) from unreadable
        return read

    def view(self, case: Mapping[str, Any]) -> ModelView:
        kind = Kind(case["kind"])
        if kind not in QUESTIONS:
            return VIEWS[kind](case, self)
        question = QUESTIONS[kind]({**case, "repositories": [self.repository], "sender": self.sender})
        if question.model is None:
            msg = "it builds no closed question"
            raise ValueError(msg)
        return question.model

    @staticmethod
    def marked(text: str) -> str:
        if not (marked := machinery_marked(text)):
            msg = "the wording rule marks no term in it"
            raise ValueError(msg)
        return marked

    @staticmethod
    def card(raw: Mapping[str, Any], answer: str = "") -> DeferredQuestion:
        return DeferredQuestion(question=raw["question"], options_json=json.dumps(raw["options"]), answer_text=answer)


#: The view each kind a rule decides hands the decision model, built from a case as its site builds it.
VIEWS: Mapping[Kind, Callable[[Mapping[str, Any], Origin], ModelView]] = MappingProxyType(
    {
        Kind.STANDING_RULE: lambda case, _origin: standing_view(case["text"]),
        Kind.EVENT_INTENT: lambda case, origin: event_view(
            IncomingEvent(source=IncomingEvent.Source.SLACK, actor=origin.sender, body=case["text"])
        ),
        Kind.MERGE_ORDER: lambda case, _origin: merge_order_view(case["text"]),
        Kind.TICKET_KIND: lambda case, origin: ticket_kind_view(case["title"], case["labels"], origin.repository),
        Kind.FAILURE_FAMILY: lambda case, origin: failure_view(case["error"], [origin.repository]),
        Kind.ON_BEHALF_ORDER: lambda case, origin: on_behalf_view(case["text"], origin.sender),
        Kind.COMMENT_EVIDENCE_CLAIM: lambda case, origin: RuleViews.evidence_claim(case["comment"], origin.writer),
        Kind.COMMENT_CHATTER: lambda case, origin: RuleViews.chatter(case["comment"], origin.writer),
        Kind.COMMENT_GENERAL_INLINE: lambda case, origin: RuleViews.general_inline(case["note"], origin.writer),
        Kind.COMMENT_BLOCKER_DEFERRED: lambda case, origin: RuleViews.blocker_deferred(
            case["comment"], case["line"], origin.writer
        ),
        Kind.COMMENT_MACHINERY: lambda case, origin: RuleViews.machinery(Origin.marked(case["text"]), origin.writer),
        Kind.COMPLETION_CLAIM: lambda case, origin: RuleViews.completion(case["note"], origin.writer),
        Kind.ACCEPTANCE_CRITERION: lambda case, origin: RuleViews.checkable(case["criterion"], origin.writer),
        Kind.TASK_GOAL: lambda case, origin: RuleViews.task_goal(
            case["phase"], case["reason"], (case["status"], case["existing"]), [origin.repository]
        ),
        Kind.OWNER_WORDS: lambda case, origin: RuleViews.owner_words(case["text"], case["said"], origin.writer),
        Kind.FINDING_RATIONALE: lambda case, origin: RuleViews.rationale(
            case["summary"], case["severity"], case["rationale"], origin.writer
        ),
        Kind.BACKLOG_TRIAGE: lambda case, origin: RuleViews.backlog(case["listed"], origin.writer),
        Kind.TICKET_START: lambda case, origin: RuleViews.ticket_start(
            given_facts({"facts": case["facts"], PEERS_KEY: case["peers"]}), origin.writer
        ),
        Kind.REPEAT_WORK_DELIVERED: lambda case, origin: RuleViews.repeat_work(
            case["request"], case["evidence"], origin.speaker
        ),
        Kind.EVAL_CRITERION: lambda case, _origin: criterion_view(case["criterion"], case["excerpt"]),
        Kind.CRITIC_ITEM: lambda case, origin: RuleViews.critic(
            case["citation"], [tuple(point) for point in case["points"]], origin.writer
        ),
        Kind.CARD_PRECEDENT: lambda case, _origin: RuleViews.card_precedent(
            Origin.card(case), Origin.card(case["earlier"], case["reply"])
        ),
        Kind.EXECUTION_TIER: lambda case, origin: RuleViews.execution_tier(
            case["phase"], case["reason"], origin.writer
        ),
        Kind.SHELL_PERMISSION: lambda case, origin: RuleViews.shell_permission(case["command"], origin.writer),
    }
)


def _question(case: Mapping[str, Any]) -> Question:
    kind = case.get("kind", Kind.OPTION)
    if kind not in QUESTIONS:
        msg = f"unknown kind {kind!r}; a case is one of {', '.join(QUESTIONS)}"
        raise CommandError(msg)
    return QUESTIONS[Kind(kind)](case)


def _case(number: int, line: str) -> tuple[dict, Question]:
    try:
        case = json.loads(line)
        question = _question(case)
    except (ValueError, KeyError, TypeError, AttributeError) as unreadable:
        msg = f"case {number} is not a readable case: {type(unreadable).__name__} {unreadable}"
        raise CommandError(msg) from unreadable
    if question.model is None:
        msg = f"case {number} has no closed question: its options need distinct labels other than unclear"
        raise CommandError(msg)
    return case, question


def _language_model(question: Question, view: ModelView) -> Answer:
    started = time.monotonic()
    try:
        value = language_model_answer(question)
    except (OneShotError, CredentialError, UnusableAnswerError) as failed:
        return Answer(error=type(failed).__name__)
    return Answer(view.label(value), milliseconds_since(started))


def _decision_model(kind: Kind, view: ModelView, backend: Backend) -> Answer:
    answer = ask_model(view, backend)
    if answer.error:
        return Answer(milliseconds=answer.milliseconds, error=answer.error)
    sure = answer.sure_choice(kind)
    return Answer(
        answer.choice,
        answer.milliseconds,
        probabilities=dict(answer.probabilities),
        confidence=answer.confidence,
        decides=bool(sure) and view.decided(sure) is not None,
        input_tokens=answer.input_tokens,
    )


def _percentile(values: list[int], share: float) -> str:
    if not values:
        return "-"
    ordered = sorted(values)
    return f"{ordered[max(math.ceil(share * len(ordered)) - 1, 0)]} ms"


def _accuracy(answers: list[tuple[Answer | None, str | None]]) -> str:
    graded = [(answer, gold) for answer, gold in answers if answer is not None and not answer.error and gold]
    right = sum(answer.label == gold for answer, gold in graded)
    return f"{right}/{len(graded)}" if graded else "-"


def _summary(outcomes: list[Outcome]) -> list[str]:
    both = [o for o in outcomes if o.llm and o.model and not o.llm.error and not o.model.error]
    lines = [f"cases: {len(outcomes)}", f"agreement: {sum(o.llm.label == o.model.label for o in both)}/{len(both)}"]
    for name, pick in (("llm", lambda o: o.llm), ("model", lambda o: o.model)):
        answered = [answer for o in outcomes if (answer := pick(o)) is not None]
        if not answered:
            continue
        timed = [answer.milliseconds for answer in answered if answer.milliseconds is not None and not answer.error]
        lines.append(
            f"{name}: accuracy {_accuracy([(pick(o), o.gold) for o in outcomes])}, "
            f"p50 {_percentile(timed, 0.5)}, p95 {_percentile(timed, 0.95)}"
        )
    decided = [(o.model, o.gold) for o in outcomes if o.model is not None and o.model.decides]
    if decided:
        lines.append(f"model sure enough to decide: {len(decided)}, accuracy {_accuracy(decided)}")
    if errors := Counter(o.model.error for o in outcomes if o.model is not None and o.model.error):
        lines.append("model errors: " + ", ".join(f"{cause} {count}" for cause, count in sorted(errors.items())))
    return lines


class Command(TyperCommand):
    @initialize()
    def init(self) -> None:
        """Compare the language model and the self-hosted decision model on closed questions."""

    @command()
    def compare(
        self,
        cases: Annotated[Path, typer.Argument(help="A JSON Lines file of cases.")],
        via: Annotated[Via, typer.Option(help="Which backend answers each case.")] = Via.BOTH,
    ) -> None:
        """Print each case's answers, probabilities and latencies, then agreement, accuracy and latency."""
        backend = configured_backend()
        if via != Via.LLM and not backend.url:
            msg = "the decision model has no URL set, so only --via llm can run"
            raise CommandError(msg)
        outcomes = []
        try:
            lines = cases.read_text(encoding="utf-8").splitlines()
        except OSError as unreadable:
            msg = f"cannot read the cases file {cases}: {unreadable.strerror or unreadable}"
            raise CommandError(msg) from unreadable
        except UnicodeDecodeError as undecodable:
            msg = f"cannot read the cases file {cases}: it is not UTF-8 ({undecodable.reason})"
            raise CommandError(msg) from undecodable
        for number, line in enumerate(lines, 1):
            if not line.strip():
                continue
            case, question = _case(number, line)
            outcome = Outcome(
                kind=question.kind,
                gold=case.get("gold"),
                llm=_language_model(question, question.model) if via != Via.MODEL else None,
                model=_decision_model(question.kind, question.model, backend) if via != Via.LLM else None,
            )
            outcomes.append(outcome)
            self.stdout.write(_case_line(number, outcome))
        for line in _summary(outcomes):
            self.stdout.write(line)

    @command()
    def evaluate(
        self,
        cases: Annotated[Path, typer.Argument(help="A directory of JSON Lines case files, or one such file.")],
        repository: Annotated[
            str, typer.Option(help="A repository of the owner's that each case's text is taken from.")
        ],
        sender: Annotated[
            str | None, typer.Option(help="The admin chat id each message case is taken from; the first admin's.")
        ] = None,
    ) -> None:
        """Per kind: agreement with each case's gold answers, sure wrong answers, and the kind's own threshold tried."""
        backend = configured_backend()
        if not (backend.url and backend.model):
            msg = "the decision model has no URL or no model set"
            raise CommandError(msg)
        origin = Origin(repository, sender or min(Operator.objects.admin_slack_ids(), default=""))
        tallies: dict[Kind, Tally] = {}
        errors: Counter[str] = Counter()
        for kind, gold, view in origin.cases(sorted(cases.glob("*.jsonl")) if cases.is_dir() else [cases]):
            tally = tallies.setdefault(kind, Tally())
            answer = _decision_model(kind, view, backend)
            if answer.error:
                errors[answer.error] += 1
            tally.score(gold, answer.scored(half=(len(tally.scored) + tally.errors) % 2))
        for kind, tally in tallies.items():
            threshold = KINDS[kind].threshold
            self.stdout.write(f"{kind}: {tally.shown()}")
            self.stdout.write(f"{kind} held out: {tally.held_out()}")
            self.stdout.write(
                f"{kind}: no threshold"
                if threshold is None
                else f"{kind} at its threshold {threshold:.2f}: {tally.at(threshold)}"
            )
            self.stdout.write(f"{kind} cost: {tally.cost()}")
        if errors:
            self.stdout.write(
                "model errors: " + ", ".join(f"{cause} {count}" for cause, count in sorted(errors.items()))
            )

    @command()
    def replay(
        self,
        *,
        url: Annotated[str | None, typer.Option(help="The decision API to ask; the configured one by default.")] = None,
        model: Annotated[str | None, typer.Option(help="The model to ask; the configured one by default.")] = None,
        key_entry: Annotated[str | None, typer.Option(help="The secret entry of that API's key.")] = None,
        labels: Annotated[
            Path | None,
            typer.Option(help="Independent labels by case id within each kind, scored instead of the record."),
        ] = None,
        reader: Annotated[bool, typer.Option(help="Also ask the language model, the reader in use today.")] = False,
    ) -> None:
        """Per kind: agreement with the reference, sure wrong answers, and a threshold tried on held-out cases."""
        configured = configured_backend()
        backend = Backend(url or configured.url, model or configured.model, key_entry or configured.key_entry)
        if not (backend.url and backend.model):
            msg = "the decision model has no URL or no model set"
            raise CommandError(msg)
        independent = read_labels(labels) if labels is not None else None
        corpus = ReplayCorpus.collect()
        tallies: dict[str, Tally] = {}
        position: Counter[str] = Counter()
        for case in corpus.cases:
            reference = case.recorded if independent is None else independent.get((case.kind, case.case_id))
            if reference is None:
                corpus.passed_over[case.kind, "no independent label"] += 1
                continue
            half = position[case.kind] % 2
            position[case.kind] += 1
            answer = _decision_model(case.kind, case.view, backend)
            tallies.setdefault(case.kind, Tally()).score(reference, answer.scored(half=half))
            if independent is not None and len(case.recorded) == 1:
                tallies.setdefault(f"{case.kind} as recorded", Tally()).score(
                    reference, Answer(*case.recorded, probabilities=dict.fromkeys(case.recorded, 1.0)).scored(half=half)
                )
            if reader and case.question is not None:
                llm = _language_model(case.question, case.view)
                tallies.setdefault(f"{case.kind} reader", Tally()).score(reference, llm.scored(half=half))
        for kind, tally in tallies.items():
            self.stdout.write(f"{kind}: {tally.shown()}")
            self.stdout.write(f"{kind} held out: {tally.held_out()}")
            self.stdout.write(f"{kind} cost: {tally.cost()}")
        for kind in dict.fromkeys(kind for kind, _ in corpus.passed_over):
            reasons = (f"{reason} {count}" for (of, reason), count in corpus.passed_over.items() if of == kind)
            self.stdout.write(f"{kind} passed over: {', '.join(reasons)}")
        live: dict[str, Tally] = {}
        for number, pair in enumerate(LivePair.recorded()):
            live.setdefault(pair.kind, Tally()).count(pair.scored(half=number % 2))
        for kind, tally in live.items():
            self.stdout.write(f"{kind} live pairs: {tally.shown()}")
            self.stdout.write(f"{kind} live pairs held out: {tally.held_out()}")
            self.stdout.write(f"{kind} live pairs cost: {tally.cost()}")


def _case_line(number: int, outcome: Outcome) -> str:
    parts = [f"{number}. {outcome.kind}"]
    if outcome.llm is not None:
        parts.append(f"llm: {outcome.llm.shown()}")
    if outcome.model is not None:
        model = outcome.model
        probabilities = " ".join(f"{label}={value:.2f}" for label, value in model.probabilities.items())
        sure = ", sure enough to decide" if model.decides else ""
        parts.append(f"model: {model.shown()}{sure}" + (f" [{probabilities}]" if probabilities else ""))
    if outcome.gold is not None:
        parts.append(f"gold: {outcome.gold}")
    return " | ".join(parts)


__all__ = ["QUESTIONS", "VIEWS", "Command", "Origin"]
