"""Ask an admin about a scoped news proposal after the scan has checked it."""

from collections.abc import Mapping

from teatree.core.asking.ladder import ask
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import MAX_EXHIBIT_CHARS, CardOption, QuestionCard
from teatree.core.models import PendingArticleSuggestion

LONG_PROPOSAL_EXHIBIT = "The proposal is longer than a card can show; its full text is kept with this question."


def record_decision(row: PendingArticleSuggestion, item: Mapping[str, object]) -> None:
    if reason := _news_drop_reason(item):
        row.settle_dropped(reason=reason)
        return
    title, body = str(item["ticket_title"]).strip(), str(item["ticket_body"]).strip()
    card = QuestionCard(
        decision=AdminDecision.PRODUCT_SCOPE,
        about=CardSubject.factory(title),
        checked=("The open backlog and the current build were checked.",),
        blocker="An admin decides which ideas to keep.",
        why="This article suggests a change we could make.",
        options=(
            CardOption(row.KEEP, "Save this proposal for future work.", recommended=True),
            CardOption(row.DECLINE, "Record that we declined the proposal."),
        ),
        subject=row.url,
        links=(("Source article", row.url),),
        exhibit=body if len(body) <= MAX_EXHIBIT_CHARS else LONG_PROPOSAL_EXHIBIT,
    )
    ask(
        "Should we keep this idea?",
        card=card,
        marker=f"{row.CARD_PREFIX}{row.url_hash}",
        private_context={"overlay": row.overlay, "ticket_title": title, "ticket_body": body},
    )


def _news_drop_reason(item: Mapping[str, object]) -> str:
    if item.get("action") != "file":
        return str(item.get("decision_reason") or "No scoped teatree change was proposed")
    if item.get("backlog_checked") is not True:
        return "The open issue backlog was not checked"
    if str(item.get("duplicate_of") or "").strip():
        return "An open issue already covers this idea"
    if item.get("base_red") is not False:
        return "The proposed check is already red or its base state is unknown"
    if not str(item.get("ticket_title") or "").strip() or not str(item.get("ticket_body") or "").strip():
        return "The scoped ticket draft is incomplete"
    return ""
