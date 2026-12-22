"""Which `:name:` codes Slack shows as an emoji, so the plain-words check does not read them as identifiers."""

import re

from teatree.types import DEFAULT_TRANSITION_EMOJIS

#: Slack shows a `:name:` code as its emoji, so a reader never sees the name; only real emoji names pass.
SLACK_EMOJI_CODE = re.compile(r"(?<![\w:]):([a-z0-9][a-z0-9_+-]*):(?![\w:])")
SLACK_EMOJI_NAMES: frozenset[str] = frozenset(
    {
        *DEFAULT_TRANSITION_EMOJIS.values(),
        *[
            "rotating_light",
            "warning",
            "x",
            "eyes",
            "hand",
            "raised_hand",
            "wave",
            "pray",
            "speech_balloon",
            "octagonal_sign",
            "information_source",
            "hammer_and_wrench",
            "hourglass",
            "hourglass_flowing_sand",
            "bulb",
            "rocket",
            "fire",
            "bell",
            "lock",
            "key",
            "mag",
            "pushpin",
            "link",
            "no_entry",
            "checkered_flag",
            "construction",
            "bug",
            "sparkles",
            "-1",
            "red_circle",
            "large_green_circle",
        ],
    }
)


def _blank_emoji(match: re.Match[str]) -> str:
    return " " * len(match.group(0)) if match.group(1) in SLACK_EMOJI_NAMES else match.group(0)


def blank_emoji_codes(text: str) -> str:
    return SLACK_EMOJI_CODE.sub(_blank_emoji, text)
