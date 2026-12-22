"""Synthetic secrets and personal data a test plants in a text, and the part of each that must never survive."""

from typing import NamedTuple

from teatree.core.factory.log_sources import HIT_CHARS


class PlantedLeak(NamedTuple):
    label: str
    line: str
    secret: str


REDACT_TERM = "ZEBRACODENAME"
_TOKEN = "glpat-" + "Zk3Qm9Xr4Tb7Wn2Vc5Hd"  # privacy-scan:allow synthetic token
_EMAIL = "maria.keller@shop-sample.io"  # privacy-scan:allow synthetic address
_BEARER = "eyJhbGciOiJSUzI1NiJ9abcdef"
_PHONE = "+49 170 1234567"
_IBAN = "DE89 3704 0044 0532 0130 00"

PLANTED_LEAKS: tuple[PlantedLeak, ...] = (
    PlantedLeak("gitlab token", f"clone with {_TOKEN} now", _TOKEN),
    PlantedLeak("key value pair", "config token: s3cr3tvalue9f8e7d6c", "s3cr3tvalue9f8e7d6c"),
    PlantedLeak("bearer header", f"sent Authorization: Bearer {_BEARER}", _BEARER),
    PlantedLeak("url userinfo", "fetched https://deploy:hunter2pass@git.example.net/x.git", "hunter2pass"),
    PlantedLeak("email", f"contact {_EMAIL} today", _EMAIL),
    PlantedLeak("phone", f"call {_PHONE} back", _PHONE),
    PlantedLeak("iban", f"pay {_IBAN} first", _IBAN),
    PlantedLeak("redact term", f"customer {REDACT_TERM} asked", REDACT_TERM),
)

HEAD_BEFORE_THE_CUT = 6


def straddling_the_cut(leak: PlantedLeak, *, lead: int = 0) -> str:
    padding = HIT_CHARS - lead - leak.line.index(leak.secret) - HEAD_BEFORE_THE_CUT
    return ("ab " * HIT_CHARS)[: padding - 1] + " " + leak.line
