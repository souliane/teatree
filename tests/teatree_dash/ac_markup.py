"""Read ac-ui component output back in dashboard tests, with the tone names ac-ui itself uses."""

import html
import re

from ac_ui.components.feedback import BADGE_CLASSES

_TONE_BY_CLASS = {css: tone for tone, css in BADGE_CLASSES.items()}
_BADGE = re.compile(
    r'<(?:span|a)(?: href="[^"]*")? class="(badge[^"]*?)(?: ac-hue-\d)?"(?: title="([^"]*)")?[^>]*>'
    r'(?:<span class="ac-glyph" aria-hidden="true">[^<]*</span>)?'
    r'<span>(.*?)</span>(?: <span class="ac-badge-value">(.*?)</span>)?</(?:span|a)>',
    re.DOTALL,
)


def badges(fragment: str) -> list[tuple[str, str, str, str]]:
    """Every ac-ui badge in *fragment* as (word, value, tone, title), the text still HTML-encoded."""
    return [
        (word.strip(), value, _TONE_BY_CLASS.get(css, css), title)
        for css, title, word, value in _BADGE.findall(fragment)
    ]


def badge_words(fragment: str) -> list[str]:
    return [html.unescape(word) for word, _value, _tone, _title in badges(fragment)]
