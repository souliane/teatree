"""How an instance shapes a merge request title from its ticket: a template and a map of change types, held as data.

Standard library and ``teatree.types`` only, so an instance's own tests can check its declared shape against its
declared title pattern.
"""

import re
import string
from collections.abc import Collection, Mapping
from dataclasses import dataclass

from teatree.types import CONVENTIONAL_TYPES

#: The names a title template may use.
TEMPLATE_FIELDS = frozenset({"type", "description", "issue_url"})
_TRAILING_TICKET = re.compile(r"\s*\([^)]*\)\s*$")
_TRAILING_FLAGS = re.compile(r"(?:\s*\[[^\]]*\])+\s*$")


def checked_template(template: str) -> str:
    """*template*, refused with the names it may use when it names another field."""
    named = {field for _text, field, _spec, _conversion in string.Formatter().parse(template) if field is not None}
    if unknown := sorted(named - TEMPLATE_FIELDS):
        msg = f"title template names {', '.join(unknown)}; it may use {', '.join(sorted(TEMPLATE_FIELDS))}"
        raise ValueError(msg)
    return template


def conventional_subject(subject: str, types: Collection[str] = ()) -> re.Match[str] | None:
    """*subject* read as ``type(scope)!: rest``, its type one of the instance's *types*, else of ``CONVENTIONAL_TYPES``.

    An instance that maps its own types shapes a title only from those, so only those name a branch.
    """
    names = "|".join(re.escape(name) for name in types or CONVENTIONAL_TYPES)
    return re.match(rf"^(?P<type>{names})(?:\((?P<scope>[^)]*)\))?!?:\s*(?P<rest>.+)$", subject, re.IGNORECASE)


def subject_prose(subject: str, types: Collection[str] = ()) -> str:
    """*subject* without a conventional ``type(scope):`` prefix and without trailing ``[flag]`` and ``(ticket)``."""
    text = subject.strip()
    if match := conventional_subject(text, types):
        text = match["rest"]
    text = _TRAILING_FLAGS.sub("", _TRAILING_TICKET.sub("", text))
    return " ".join(text.split())


@dataclass(frozen=True, slots=True)
class TitleShape:
    """An instance's title template, its map of change types, and the title pattern its titles must pass."""

    template: str
    types: Mapping[str, str]
    title_regex: str

    def title(self, *, kind: str, subject: str, issue_url: str) -> str:
        """The title the template makes of the ticket's issue, change type and prose; *subject* when it makes none.

        *kind* is the change type the branch names, read through the type map (an empty map takes it as it is). The
        subject is kept when it already names the issue and passes the pattern, when there is no template, issue,
        mapped type or prose, and when the shaped title would not pass the pattern.
        """
        passes = re.compile(self.title_regex).search
        if not self.template or not issue_url or (issue_url in subject and passes(subject)):
            return subject
        title_type = self.types.get(kind, "") if self.types else kind
        prose = subject_prose(subject, self.types)
        if not title_type or not prose:
            return subject
        shaped = self.template.format(type=title_type, description=prose, issue_url=issue_url)
        return shaped if passes(shaped) else subject
