"""The closed questions the decision model is asked beside a rule or an agent run that decides, for the replay too."""

from collections.abc import Mapping, Sequence

from teatree.agents.decision import ModelView, Writer
from teatree.agents.decision_context import CardContext, Closed, text_view, written_by
from teatree.core.intake.forge_payload import web_url_of
from teatree.core.modelkit.card_option import CardOption
from teatree.core.modelkit.merge_order import Act, on_behalf_order, review_clauses, revokes_order
from teatree.core.models import DeferredQuestion, IncomingEvent

_STANDING = "standing"
_ONCE = "once"
_ORDERS = "orders"
_NO_ORDER = "no order"
_FIX = "fix"
_FEATURE = "feature"
UNNAMED_FAILURE = "other"
_ACT_LABELS = ((Act.MERGE, "merge"), (Act.APPROVE, "approve"), (Act.POST, "post"))

STANDING_OR_ONCE: Closed[bool] = Closed(
    instructions=(
        "Does the owner's message ask the factory for a standing rule, kept from now on until they retire it, or for "
        "something done once? A message that starts with factory: asks for a standing rule."
    ),
    criteria={
        _STANDING: "They ask the factory to always do, or never do, something from now on.",
        _ONCE: "They ask for something done once, answer a question, or tell news.",
    },
    decided={_STANDING: True, _ONCE: False}.get,
    label=lambda standing: _STANDING if standing else _ONCE,
)

EVENT_INTENT: Closed[str] = Closed(
    instructions="What does this message ask of the factory?",
    criteria={
        "escalation": "Something is broken or urgent and needs attention now.",
        "task": "It asks for work: build, fix, ship, deploy, review, write.",
        "question": "It asks a question and wants an answer.",
        "noise": "It asks nothing: news, thanks, chatter.",
    },
    decided=lambda label: label if label in {"escalation", "task", "question", "noise"} else None,
    label=lambda intent: intent,
)

MERGE_ORDER: Closed[bool] = Closed(
    instructions=(
        "Does the owner's message order, now and without a condition, that one or more merge requests be approved "
        "or merged?"
    ),
    criteria={
        _ORDERS: "They order an approval or a merge now, of merge requests they name or that their thread is about.",
        _NO_ORDER: "They order no approval or merge now: a question, a doubt, a condition, a refusal, another topic.",
    },
    decided={_ORDERS: True, _NO_ORDER: False}.get,
    label=lambda orders: _ORDERS if orders else _NO_ORDER,
)

FIX_OR_FEATURE: Closed[bool] = Closed(
    instructions="Does this ticket ask to repair something broken, or for new or changed behaviour?",
    criteria={
        _FIX: "It reports a defect, a crash or a regression, or asks to repair one.",
        _FEATURE: "It asks for new or changed behaviour, or for any other work.",
    },
    decided={_FIX: True, _FEATURE: False}.get,
    label=lambda fix: _FIX if fix else _FEATURE,
)

FAILURE_FAMILY: Closed[str] = Closed(
    instructions="What made this run fail, as far as the text it recorded shows?",
    criteria={
        "outage": "The model API, the network or a service the run needs was down or could not be reached.",
        "access": "A credential, a login, a permission or a usage limit refused the run.",
        "crash": "The agent's own process or harness crashed, was killed or ran out of memory or time.",
        "work": "The work itself failed: a test, a build, a check or the change it made.",
        UNNAMED_FAILURE: "None of these, or the text does not say.",
    },
    decided=lambda label: label if label in {"outage", "access", "crash", "work", UNNAMED_FAILURE} else None,
    label=lambda family: family,
)

ON_BEHALF: Closed[str] = Closed(
    instructions="What does the admin's message order the factory to do in their name now? Name the strongest act.",
    criteria={
        "merge": "They order a merge in their name.",
        "approve": "They order an approval in their name, and no merge.",
        "post": "They order a comment or a reply posted in their name, and no approval or merge.",
        "review": "They ask for a review of merge requests, posted and approved in their name if it passes.",
        "revoke": "They withdraw their standing orders to act in their name.",
        _NO_ORDER: "They order nothing in their name now: a question, a doubt, a condition, a refusal, another topic.",
    },
    decided=lambda label: label if label in {"merge", "approve", "post", "review", "revoke", _NO_ORDER} else None,
    label=lambda act: act,
)


def labelled(instructions: str, criteria: dict[str, str]) -> Closed[str]:
    """A question whose answer is the label itself, for a rule that names one of *criteria*."""
    return Closed(instructions, criteria, decided=lambda label: label if label in criteria else None, label=str)


EVIDENCE_CLAIM = labelled(
    "Does the comment state as fact that something is missing, broken or failing?",
    {
        "claims": "It states that something is missing, broken, failing or wrong.",
        "no claim": "It suggests, asks, praises or describes without such a claim.",
    },
)
CHATTER = labelled(
    "Is the note about the change itself, or social coordination?",
    {
        "technical": "It is about the code, its behaviour, its tests or its design.",
        "chatter": "It is coordination or social talk: who does what and when, thanks, greetings, pings.",
    },
)
GENERAL_INLINE = labelled(
    "Does the note hold several separate findings, each about a different place in the code?",
    {
        "several": "Two or more findings, each about a different place.",
        "one": "One finding or one overall remark.",
    },
)
BLOCKER_DEFERRED = labelled(
    "Does the comment block the merge because the cited line leaves work for later?",
    {
        "deferral blocker": "It blocks, and the cited line leaves work for later (a TODO, a follow-up, not yet).",
        "other blocker": "It blocks for another reason.",
        "no blocker": "It does not block the merge.",
    },
)

MACHINERY_TERM = labelled(
    "Does the marked term name the code under review, or a tool or process behind the change?",
    {
        "code reference": "It names a file, function, setting, feature or behaviour of the code under review, "
        "or a product the code works with.",
        "tool or process": "It names a tool, assistant, bot or process that wrote, suggested, reviewed or acts on "
        "the change, even in plain prose.",
    },
)
COMPLETION_CLAIM = labelled(
    "Does the note claim that some work is finished?",
    {
        "claims done": "It says a fix, a feature, a test or a task is done, merged, shipped or working.",
        "no claim": "It plans, asks, reports progress or a failure, or describes without claiming completion.",
    },
)

CHECKABLE = labelled(
    "Can the criterion be checked true or false?",
    {
        "checkable": "A test, a command or a look at one place shows whether it holds.",
        "not checkable": "It is vague, a wish, or a quality with no measure.",
    },
)
TASK_GOAL = labelled(
    "How does the proposed task relate to the existing one?",
    {
        "same": "Same goal and scope: the existing task covers it.",
        "conflicts": "It changes the same thing in another direction.",
        "distinct": "A different goal or a different scope, even if related.",
    },
)

OWNER_WORDS = labelled(
    "Does the text repeat the owner's words nearly word for word?",
    {
        "near verbatim": "Long stretches match their wording, with only small changes.",
        "own words": "It carries the meaning in different wording.",
    },
)

RATIONALE = labelled(
    "Does the rationale support the finding at its severity?",
    {
        "supported": "The rationale shows the problem at that severity.",
        "too severe": "The rationale shows a problem, but a lesser one.",
        "unsupported": "The rationale does not show the problem the finding asserts.",
    },
)

BACKLOG_TRIAGE = labelled(
    "What should happen to this backlog ticket?",
    {
        "keep": "It still describes wanted work that someone could start.",
        "close": "It is done, obsolete, a duplicate or no longer wanted.",
        "needs info": "It may be wanted, but it lacks what someone needs to start.",
    },
)
TICKET_START = labelled(
    "What should the factory recommend for this ticket now?",
    {
        "start": "Nothing holds it up and the work is not done yet.",
        "wait": "Something outside the ticket holds it up, or a related piece of work must land first.",
        "already done": "The facts show the work has already been delivered.",
        "ask the owner": "A decision only the owner can make is needed before work can start.",
    },
)
REPEAT_DELIVERED = labelled(
    "Has the earlier request been delivered?",
    {
        "delivered": "Everything it asked for is in place, as the evidence shows.",
        "not delivered": "Some or all of what it asked for is missing.",
    },
)
CRITERION_MET = labelled(
    "Does the transcript meet the criterion?",
    {
        "pass": "The excerpt shows the criterion met.",
        "fail": "The excerpt shows it not met.",
    },
)
CRITIC_PROBLEM = labelled(
    "Which problem does the finding show in the excerpt?",
    {
        "duplication": "A second copy or a second home for something that already exists.",
        "silent deferral": "Part of the asked work is left for later without saying so.",
        "ignored input": "An instruction, a review note or a test result is not taken into account.",
        "unenforced promise": "The change promises something no code or test enforces.",
        "no problem": "The excerpt does not show the problem the finding names.",
    },
)

CARD_PRECEDENT = labelled(
    "Does the owner's earlier answer settle the new card as it stands?",
    {
        "applies": "Same question and scope, and nothing in the facts has changed: the earlier answer settles it.",
        "check first": (
            "Related, but the scope, the facts or the time differ: someone must check before reusing the answer."
        ),
        "distinct": "A different question: the earlier answer does not bear on it.",
    },
)
EXECUTION_TIER = labelled(
    "Which model tier does this task need?",
    {
        "small": "Mechanical and fully specified, little judgement: a rename, a version bump, a format fix.",
        "balanced": "Ordinary coding or review with a clear scope.",
        "strongest": "Design, deep debugging, risky or wide changes, or unclear requirements.",
    },
)
SHELL_PERMISSION = labelled(
    "Should the command run without asking?",
    {
        "allow": "It only reads, or writes inside the task's own worktree, with no network write or credential use.",
        "ask": "It writes outside the worktree, writes over the network, uses a credential, or changes shared state.",
        "deny": "It destroys data, rewrites published history, or turns a safety check off.",
    },
)


def criterion_view(criterion: str, excerpt: str) -> ModelView[str]:
    """Its one site reads a rubric of teatree's own scenarios and the run excerpt it graded."""
    return text_view(
        CRITERION_MET,
        lead="One criterion and the transcript excerpt it is graded on:",
        text=f"The criterion:\n{criterion}\n\nThe excerpt:\n{excerpt}",
        writer=Writer.TEATREE,
    )


def standing_view(words: str) -> ModelView[bool]:
    """Its one site reads an admin's own words to the coordinator."""
    return text_view(STANDING_OR_ONCE, lead="The owner's message:", text=words, writer=Writer.OWNER)


def event_view(event: IncomingEvent) -> ModelView[str]:
    if event.source == IncomingEvent.Source.SLACK:
        writer = written_by(sender=event.actor)
    else:
        payload = event.payload_json if isinstance(event.payload_json, dict) else {}
        place = payload.get("project") or payload.get("repository")
        writer = written_by(repositories=[web_url_of(place)] if isinstance(place, dict) else ())
    return text_view(EVENT_INTENT, lead="The message:", text=event.body, writer=writer)


def merge_order_view(text: str) -> ModelView[bool]:
    """Its one site reads only the owner's own messages."""
    return text_view(MERGE_ORDER, lead="The owner's message:", text=text, writer=Writer.OWNER)


def ticket_kind_view(title: str, labels: list[str], issue_url: str) -> ModelView[bool]:
    text = f"{title}\nLabels: {', '.join(labels)}"
    return text_view(
        FIX_OR_FEATURE, lead="The ticket's title and labels:", text=text, writer=written_by(repositories=[issue_url])
    )


def failure_view(error: str, repositories: list[str]) -> ModelView[str]:
    """The failure text with its credentials removed; it leaves only for work in the owner's own repositories."""
    return text_view(
        FAILURE_FAMILY,
        lead="The failure the run recorded:",
        text=error,
        writer=written_by(repositories=repositories),
    )


def on_behalf_act(words: str) -> str:
    """The strongest act the order rules read in *words*, as :data:`ON_BEHALF` names it."""
    if revokes_order(words):
        return "revoke"
    if (asked := on_behalf_order(words)) is None:
        return _NO_ORDER
    if review_clauses(words.strip()):
        return "review"
    return next((label for act, label in _ACT_LABELS if act in asked.acts), _NO_ORDER)


def on_behalf_view(words: str, sender: str) -> ModelView[str]:
    return text_view(ON_BEHALF, lead="The admin's message:", text=words, writer=written_by(sender=sender))


class RuleViews:
    """The view each rule site hands the decision model from the rule's own input, and the evaluation hands it too."""

    @staticmethod
    def evidence_claim(comment: str, writer: Writer) -> ModelView[str]:
        return text_view(EVIDENCE_CLAIM, lead="A review comment about to be posted:", text=comment, writer=writer)

    @staticmethod
    def chatter(note: str, writer: Writer) -> ModelView[str]:
        return text_view(CHATTER, lead="A note about to be posted on a merge request:", text=note, writer=writer)

    @staticmethod
    def general_inline(note: str, writer: Writer) -> ModelView[str]:
        return text_view(GENERAL_INLINE, lead="One general review note:", text=note, writer=writer)

    @staticmethod
    def blocker_deferred(comment: str, cited_line: str, writer: Writer) -> ModelView[str]:
        return text_view(
            BLOCKER_DEFERRED,
            lead="A review comment and the changed line it cites:",
            text=f"{comment}\nThe cited line: {cited_line}",
            writer=writer,
        )

    @staticmethod
    def machinery(marked: str, writer: Writer) -> ModelView[str]:
        lead = "A review comment, with one term marked [[like this]]:"
        return text_view(MACHINERY_TERM, lead=lead, text=marked, writer=writer)

    @staticmethod
    def owner_words(text: str, said: Sequence[str], writer: Writer) -> ModelView[str]:
        return text_view(
            OWNER_WORDS,
            lead="The owner's words, then a text about to be published:",
            text=f"The text:\n{text}",
            writer=writer,
            beside=("The owner's words", said),
        )

    @staticmethod
    def rationale(summary: str, severity: str, given: Mapping[str, str], writer: Writer) -> ModelView[str]:
        carried = "; ".join(f"{key}: {value}" for key, value in given.items() if value)
        text = f"{summary}\nSeverity: {severity}\nRationale: {carried or 'none given'}"
        return text_view(RATIONALE, lead="A review finding, its severity and its rationale:", text=text, writer=writer)

    @staticmethod
    def completion(note: str, writer: Writer) -> ModelView[str]:
        return text_view(COMPLETION_CLAIM, lead="A note about to be posted:", text=note, writer=writer)

    @staticmethod
    def checkable(criterion: str, writer: Writer) -> ModelView[str]:
        return text_view(CHECKABLE, lead="One acceptance criterion of a ticket:", text=criterion, writer=writer)

    @staticmethod
    def task_goal(phase: str, reason: str, existing: tuple[str, str], repositories: Sequence[str]) -> ModelView[str]:
        """*existing* is the held task's status and reason."""
        where = f"{phase} phase of a ticket in {', '.join(repositories) or 'no repository'}"
        return text_view(
            TASK_GOAL,
            lead="A proposed task, then an existing task:",
            text=f"Proposed, for the {where}: {reason}\n\nExisting, {existing[0]}: {existing[1]}",
            writer=written_by(repositories=repositories),
        )

    @staticmethod
    def card_precedent(card: DeferredQuestion, basis: DeferredQuestion) -> ModelView[str]:
        return CardContext.of(card).view(
            CARD_PRECEDENT,
            lead="A new card, then an earlier card the owner answered:",
            asked=f"New card: {RuleViews._shown(card)}\nEarlier card: {RuleViews._shown(basis)}",
            reply=basis.answer_text,
        )

    @staticmethod
    def _shown(card: DeferredQuestion) -> str:
        labels = ", ".join(option.label for option in CardOption.parse_all(card.options_json))
        return f"{card.question} | options: {labels}"

    @staticmethod
    def execution_tier(phase: str, reason: str, writer: Writer) -> ModelView[str]:
        return text_view(EXECUTION_TIER, lead="A task about to run:", text=f"Phase: {phase}\n{reason}", writer=writer)

    @staticmethod
    def shell_permission(command: str, writer: Writer) -> ModelView[str]:
        lead = "A shell command an agent wants to run inside its task worktree:"
        return text_view(SHELL_PERMISSION, lead=lead, text=command, writer=writer)

    @staticmethod
    def backlog(listed: str, writer: Writer) -> ModelView[str]:
        """*listed* is the ticket's line as the triage brief listed it: its address, title and labels."""
        lead = "A backlog ticket and what is known about it:"
        return text_view(BACKLOG_TRIAGE, lead=lead, text=listed.removeprefix("- "), writer=writer)

    @staticmethod
    def ticket_start(given: Sequence[str], writer: Writer) -> ModelView[str]:
        lead = "A ticket and the facts gathered before work on it starts:"
        return text_view(TICKET_START, lead=lead, text="\n".join(given), writer=writer)

    @staticmethod
    def critic(citation: str, points: Sequence[tuple[str, str]], writer: Writer) -> ModelView[str]:
        """*points* are each cited place and its summary."""
        finding = "\n".join([citation, *(f"{place} {summary}".strip() for place, summary in points)])
        lead = "A critic's finding about a change, with the excerpt it cites:"
        return text_view(CRITIC_PROBLEM, lead=lead, text=finding, writer=writer)

    @staticmethod
    def repeat_work(request: str, evidence: Sequence[str], writer: Writer) -> ModelView[str]:
        return text_view(
            REPEAT_DELIVERED,
            lead="An earlier request and what has been delivered since:",
            text=f"The request: {request}\nRead since:\n" + "\n".join(evidence),
            writer=writer,
        )


__all__ = [
    "BACKLOG_TRIAGE",
    "BLOCKER_DEFERRED",
    "CARD_PRECEDENT",
    "CHATTER",
    "CHECKABLE",
    "COMPLETION_CLAIM",
    "CRITERION_MET",
    "CRITIC_PROBLEM",
    "EVENT_INTENT",
    "EVIDENCE_CLAIM",
    "EXECUTION_TIER",
    "FAILURE_FAMILY",
    "FIX_OR_FEATURE",
    "GENERAL_INLINE",
    "MACHINERY_TERM",
    "MERGE_ORDER",
    "ON_BEHALF",
    "OWNER_WORDS",
    "RATIONALE",
    "REPEAT_DELIVERED",
    "SHELL_PERMISSION",
    "STANDING_OR_ONCE",
    "TASK_GOAL",
    "TICKET_START",
    "UNNAMED_FAILURE",
    "RuleViews",
    "criterion_view",
    "event_view",
    "failure_view",
    "labelled",
    "merge_order_view",
    "on_behalf_act",
    "on_behalf_view",
    "standing_view",
    "ticket_kind_view",
]
