"""One option of an owner card, and what its text may ask of the owner or promise them."""

import dataclasses
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, NotRequired, TypedDict

if TYPE_CHECKING:
    from teatree.core.modelkit.card_subject import CardSubject

#: A step an option leaves to the owner: a terminal, a command to run, or a post they write themselves.
_TERMINAL = r"terminal(?!\s+(?:state|status|phase|step|result))|shell|console|command line"
OWNER_STEP = re.compile(
    rf"\b(?:your|a|the|an)\s+(?:own\s+)?(?:{_TERMINAL})\b"
    r"|\bt3\s+[a-z]"
    r"|\b(?:run|type|execute)\b[^.?!]{0,30}\b(?:command|script|yourself|myself)\b"
    r"|\b(?:post|paste)\b[^.?!]{0,30}\b(?:yourself|myself)\b"
    r"|\byou\s+(?:run|post|paste|type)\b",
    re.IGNORECASE,
)
DELEGATION_REPLIES = (
    "the factory chooses",
    "the factory decides",
    "up to you",
    "you decide",
    "you pick",
    "your call",
)


class OptionDict(TypedDict):
    """An option as stored in ``options_json``: the ``AskUserQuestion`` shape plus the recommended marker."""

    label: str
    description: str
    recommended: NotRequired[bool]


@dataclass(frozen=True, slots=True)
class Recommendation:
    option: "CardOption | None" = None
    conflicting: bool = False

    @property
    def choice(self) -> "CardOption | None":
        return self.option if self.option is not None and self.option.label.strip() else None

    @property
    def missing(self) -> bool:
        return self.option is None and not self.conflicting

    @classmethod
    def of(cls, options_json: str) -> "Recommendation":
        return CardOption.recommendation(CardOption.parse_all(options_json))

    def picks(self, option: "CardOption | None") -> bool:
        return option is not None and option == self.choice


@dataclass(frozen=True, slots=True)
class CardOption:
    """One answer the owner can pick: its label, what happens when it is picked, and whether it is the advice."""

    label: str
    description: str
    recommended: bool = dataclasses.field(default=False, kw_only=True)

    def as_dict(self) -> OptionDict:
        option = OptionDict(label=self.label, description=self.description)
        if self.recommended:
            option["recommended"] = True
        return option

    @classmethod
    def from_raw(cls, raw: object) -> "CardOption | None":
        if isinstance(raw, str):
            return cls(raw, "")
        if isinstance(raw, Mapping):
            return cls(
                str(raw.get("label", "")), str(raw.get("description", "")), recommended=raw.get("recommended") is True
            )
        return None

    @classmethod
    def parse_all(cls, options_json: str) -> tuple["CardOption", ...]:
        try:
            raw = json.loads(options_json) if options_json else []
        except ValueError:
            return ()
        return cls.from_options(raw) if isinstance(raw, list) else ()

    @classmethod
    def from_options(cls, raw: Iterable[object]) -> tuple["CardOption", ...]:
        return tuple(option for item in raw if (option := cls.from_raw(item)) is not None)

    @staticmethod
    def is_delegation(text: str) -> bool:
        return " ".join(text.casefold().split()).rstrip(" .!") in DELEGATION_REPLIES

    @staticmethod
    def recommendation(options: Iterable["CardOption"]) -> Recommendation:
        marked = [option for option in options if option.recommended]
        if len(marked) > 1:
            return Recommendation(conflicting=True)
        return Recommendation(option=marked[0] if marked else None)


@dataclass(frozen=True, slots=True)
class AllowableGate:
    """A gate a card's yes may open: on which kind of item, and the words that option shows before the item's link."""

    kind: str
    words: str


ALLOWABLE_GATES: Mapping[str, AllowableGate] = {
    "raw_issue_write": AllowableGate("issue", "Lets me post a note on"),
    "product_approval": AllowableGate("merge_request", "Lets me approve and merge"),
    "replace_pushed_branch": AllowableGate("issue", "Replaces the pushed copy at"),
}


def permission_line(gate: str, about: "CardSubject | None") -> str:
    """What a yes opening *gate* on *about* shows word for word, or ``""`` when no card may open it there."""
    allowed = ALLOWABLE_GATES.get(gate)
    if allowed is None or about is None or about.kind != allowed.kind or not about.url:
        return ""
    return f"{allowed.words} {about.url}"


def with_permission_shown(
    options: Iterable[CardOption], gate: str, about: "CardSubject | None"
) -> tuple[CardOption, ...]:
    """*options* with the yes option of a card that opens *gate* saying so, with the bare link it opens it on."""
    line = permission_line(gate, about)
    return tuple(dataclasses.replace(o, description=line) if line and o.recommended else o for o in options)


def allowed_gate_problems(gate: str, about: "CardSubject | None", options: Iterable[CardOption]) -> list[str]:
    if not gate:
        return []
    allowed = ALLOWABLE_GATES.get(gate)
    if allowed is None:
        return [f"a card cannot allow the gate {gate!r}; choose from {', '.join(ALLOWABLE_GATES)}"]
    if not permission_line(gate, about):
        return [f"a card that allows {gate} is about the {allowed.kind} it allows it on: pass --subject-url"]
    if not any(option.recommended for option in options):
        return [f"a card that allows {gate} shows it on a recommended yes option: pass --options"]
    return []


def owner_step_problems(texts: Iterable[str]) -> list[str]:
    """A step an option leaves to the owner; they only tap an option or reply, and the factory does every step."""
    return [
        f"option text asks the owner to do a step ({found.group(0)!r}); the factory does every step, "
        "so offer only options a tap or a reply settles"
        for text in texts
        if (found := OWNER_STEP.search(text))
    ]
