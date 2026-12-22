"""The wording of a dream finding's rule, shared by the code that records it and the migration that rewrote old rows."""

ADMIN_RULE_KEY = "dream_admin_rule"


def must_fix_rule(reference: str) -> str:
    return (
        f"MUST-FIX: a person had to repeat a correction or showed frustration in {reference}; "
        "the fix removes that repeat."
    )


def admin_rule_pointer(card: str) -> str:
    return f"Apply the rule an admin wrote on {card}."
