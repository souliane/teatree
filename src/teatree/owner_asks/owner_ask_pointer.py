"""What the store keeps of the owner's words: digests, a pointer and a bounded summary, never the words."""

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from operator import itemgetter

from teatree.hooks.verbatim_paste import shingle_digests

SUMMARY_CHARACTERS = 240
DIGEST_CHARACTERS = 64
SHORT_DIGEST_CHARACTERS = 12
SNAPSHOT_SCHEMA = 2
SNAPSHOT_FILENAME = "owner-asks.json"
ASKS_COMMAND = "t3 teatree asks"
FILING_ROW_KIND = "owner-message-filing"
LINK_DISPATCH = "dispatch"
LINK_WORKER_LOST = "worker_lost"
FILE_AS_A_REQUEST = '--summary "<your own summary>" [--ask <ask_id>]'
FILE_AS_NO_ASK = '--not-an-ask "<reason>"'
FILE_AS_A_CARD_ANSWER = "--card <question_id>"
FILE_DISPOSITIONS = (FILE_AS_A_REQUEST, FILE_AS_NO_ASK, FILE_AS_A_CARD_ANSWER)

short_digest: Callable[[str], str] = itemgetter(slice(SHORT_DIGEST_CHARACTERS))


@dataclass(frozen=True, slots=True)
class Fingerprint:
    text_sha256: str
    shingle_digests: tuple[str, ...]


def exact_digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def digest(words: str) -> str:
    return exact_digest(" ".join(words.split()).casefold())


def fingerprint_of(words: str) -> Fingerprint:
    return Fingerprint(digest(words), tuple(sorted(shingle_digests(words))))


def file_command(message_id: int | str, *dispositions: str, asks: str = ASKS_COMMAND) -> str:
    return f"{asks} file {message_id} {' | '.join(dispositions or FILE_DISPOSITIONS)}"


def reply_note(answer: str) -> str:
    return f"owner replied (sha256 {short_digest(digest(answer))}, {len(answer.split())} words)"
