"""The factory's reading of an owner ask, written and checked before it can reach the person who must confirm it."""

from teatree.ops.models.owner_ask import OwnerAsk, OwnerAskError, OwnerAskVersion
from teatree.ops.models.owner_ask_confirmation import Confirmation
from teatree.owner_asks.cards import restatement_problems
from teatree.owner_asks.owner_ask_pointer import digest, fingerprint_of
from teatree.utils.credential_scrub import scrub


def _parts(does: str, does_not: str, touches: str) -> tuple[str, str, str]:
    parts = {"does": does, "does-not": does_not, "touches": touches}
    if blank := [name for name, words in parts.items() if not words.strip()]:
        msg = (
            f"a reading says what it will do, what it will not do and what it touches: --{', --'.join(blank)} is blank"
        )
        raise OwnerAskError(msg)
    return (scrub(does.strip()), scrub(does_not.strip()), scrub(touches.strip()))


def _reading(parts: tuple[str, str, str]) -> str:
    does, does_not, touches = parts
    return f"Will do: {does} / Will not do: {does_not} / Touches: {touches}"


def _copies_the_owner(ask: OwnerAsk, parts: tuple[str, str, str], reading: str) -> bool:
    part_digests = {digest(part) for part in parts}
    reading_shingles = set(fingerprint_of(reading).shingle_digests)
    return any(
        message.text_sha256 in part_digests or reading_shingles & set(message.shingle_digests)
        for message in ask.messages.all()
    )


def restate(ask: OwnerAsk, *, does: str, does_not: str, touches: str, summary: str = "") -> OwnerAskVersion:
    """Record the reading as one proposed version; the owner-ask tick raises the card that asks for the yes."""
    ask.require_open()
    if (refusal := Confirmation(ask).restate_refusal) is not None:
        raise OwnerAskError(refusal)
    parts = _parts(does, does_not, touches)
    reading = _reading(parts)
    if _copies_the_owner(ask, parts, reading):
        msg = (
            f"ask:{ask.pk}: the reading copies the owner's words, which are never repeated: write it in your own words"
        )
        raise OwnerAskError(msg)
    if problems := restatement_problems(ask, reading):
        msg = f"ask:{ask.pk}: the card could not show this reading whole ({'; '.join(problems)}): shorten it"
        raise OwnerAskError(msg)
    return Confirmation(ask).propose(reading, summary=summary)
