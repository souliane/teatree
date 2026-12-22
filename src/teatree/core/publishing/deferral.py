"""A pull request body or a close rationale that defers work must cite the open obligation that carries it.

The wording that defers is the ``_DEFERRAL`` pattern below. The text then needs ``obligation:<id>`` of a row the
ledger holds open; a core without a ledger has nothing to cite, so the gate is off.
"""

import re

from teatree.core.modelkit.gate_registry import OPEN_OBLIGATION, get_resolver

_DEFERRAL = re.compile(
    r"\bfollow(?:[- ]up|up(?!\s+loop\b))\b|\blater\b|\bnot (?:yet )?wired\b|\bafter monitoring\b", re.IGNORECASE
)
_CITATION = re.compile(r"\bobligation:(\d+)\b")
_CODE = re.compile(r"```.*?```|`[^`\n]*`", re.DOTALL)


def deferral_refusal(text: str) -> str | None:
    """Why *text* may not be published as written, or ``None`` when it defers nothing or cites an open obligation."""
    if (deferred := _DEFERRAL.search(_CODE.sub(" ", text or ""))) is None:
        return None
    try:
        is_open = get_resolver(OPEN_OBLIGATION)
    except KeyError:
        return None
    if any(is_open(int(cited)) for cited in _CITATION.findall(text)):
        return None
    return (
        f"the text says {deferred.group(0)!r}, which defers work: raise it on the work ledger (the MCP tool "
        "asks_raise_obligation, or the session's `asks raise`) and cite obligation:<id> of that open row"
    )
