"""The model pin: a Claude model id must name its exact version, and the version must be the pinned generation.

An unversioned id follows the provider's newest release, so what a task runs on would change without a word. This is
the pure judgement; the runner asks it before a turn is billed. A model that is not a Claude id (a provider-prefixed
router handle, an OpenAI id) is another catalog's business and passes, and an unset model inherits the user's default
and is not judged.

Adopting a newer generation is a deliberate edit of :data:`PINNED_GENERATION`, reviewed like any other change.
"""

import re
from typing import Final

PINNED_GENERATION: Final = "5-5"

_ALIASES: Final = frozenset({"sonnet", "opus", "haiku", "fable"})
_SUFFIX: Final = re.compile(r"[@\[].*$")
_CLAUDE_ID: Final = re.compile(r"^claude-(?P<family>[a-z]+)(?:-(?P<major>\d+))?(?:-(?P<minor>\d+))?(?:-\d{8})?$")


def pin_violation(model: str | None) -> str | None:
    """Why *model* may not run, or ``None`` when it is pinned, inherited, or not a Claude id."""
    if not model:
        return None
    base = _SUFFIX.sub("", model.strip().lower())
    if base in _ALIASES:
        return (
            f"`{model}` is an alias that follows the provider's newest release, so a model update changes it silently; "
            f"name the exact id (`claude-{base}-{PINNED_GENERATION}`)"
        )
    if not base.startswith("claude-"):
        return None
    found = _CLAUDE_ID.match(base)
    if found is None or found["minor"] is None:
        return (
            f"`{model}` names no full version, so a model update can change what it runs; "
            f"name the exact id (`claude-<family>-{PINNED_GENERATION}`)"
        )
    generation = f"{found['major']}-{found['minor']}"
    if generation != PINNED_GENERATION:
        return (
            f"`{model}` is generation {generation.replace('-', '.')} and the pinned generation is "
            f"{PINNED_GENERATION.replace('-', '.')}; move the pin deliberately (`teatree.config.model_pin`) "
            f"rather than let a setting drift"
        )
    return None
