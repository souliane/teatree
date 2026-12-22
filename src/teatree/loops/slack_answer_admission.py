"""Whether the reactive Slack-answer cycle may run: it rides the ``inbox`` loop's enable verdict.

Under the token-outage preset the model is unavailable, but the cycle's receipt, routing and no-model replies need no
model, so the cycle still runs; a hold, a manual override or any other preset masks it as before.
"""

from teatree.loops.enable_verdict import admits_through_a_token_outage
from teatree.loops.inbox.loop import MINI_LOOP as INBOX_LOOP

SLACK_ANSWER_LOOP = INBOX_LOOP.name
MASKED_REASON = f"the `{SLACK_ANSWER_LOOP}` loop is masked by the active preset, a hold or an override"


def slack_answer_admitted() -> bool:
    return admits_through_a_token_outage(SLACK_ANSWER_LOOP)


__all__ = ["MASKED_REASON", "SLACK_ANSWER_LOOP", "slack_answer_admitted"]
