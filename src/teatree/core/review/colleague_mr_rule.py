"""How a reviewer treats a merge request it did not author, stated once."""

from typing import Final

COLLEAGUE_MR_RULE_POINTS: Final[tuple[str, ...]] = (
    (
        "1. Post nits, each one labelled `Nit:`: an envelope nit gets the label from the poster, "
        "a hand post only when you write it. Post all other findings as plain text."
    ),
    (
        "2. Double-check everything before posting: every comment must be legit with certainty. A finding still "
        "in doubt after an independent recheck is not posted, or is turned into a question (point 3)."
    ),
    (
        "3. If not sure whether a change is wanted, don't block: ask the question as an inline comment. In a "
        "review envelope that is a `nit` finding anchored on the line, whose summary is the question."
    ),
    "4. A merge request may do more than the ticket asks; that alone is never a reason to block or to hold.",
    '5. Ask "is this really wanted?" only when the behaviour looks weird or risky.',
    (
        "6. Block only on real breakage shown with evidence (correctness, data, tenant isolation, "
        "security-sensitive behaviour: a BLOCKING kind of the finding standard). A behaviour change that only "
        "looks unwanted is a question, never a hold. A reviewer never claims a review or an approval it did not do."
    ),
    (
        "7. Read the merge request's discussions before returning findings: a point a colleague already raised there "
        "is not returned again, even in other words."
    ),
)

COLLEAGUE_MR_RULE: Final[str] = "\n".join(
    ("ON A COLLEAGUE'S MERGE REQUEST (one you did not author):", *COLLEAGUE_MR_RULE_POINTS)
)
