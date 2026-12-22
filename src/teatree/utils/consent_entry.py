"""Where a person's approval consent is stored: one secret-store entry per person and forge, never a table row."""


def approval_consent_entry(forge: str, handle: str) -> str:
    return f"{forge}/user/{handle}/approval-consent"
