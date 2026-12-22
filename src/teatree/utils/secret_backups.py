"""Unique UTC-stamped backup names shared by the facade and password-store copy."""

from datetime import datetime
from secrets import token_hex

BACKUP_MARKER = ".bak-"
STAMP_FORMAT = "%Y%m%dT%H%M%SZ"


def backup_name(key: str, at: datetime) -> str:
    return f"{key}{BACKUP_MARKER}{at.strftime(STAMP_FORMAT)}-{token_hex(8)}"
