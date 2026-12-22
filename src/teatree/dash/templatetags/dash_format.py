"""Dashboard text filters — the owner's standing formatting directive, in HTML.

Code symbols and file paths render monospace on every surface the factory writes
to. The Slack digest backticks them; here they become ``<code>``. Detection is the
shared :func:`~teatree.core.code_tokens.rewrite_code_tokens`, so the two surfaces
cannot disagree about what a code token is.
"""

from django import template
from django.utils.html import escape
from django.utils.safestring import SafeString, mark_safe

from teatree.core.code_tokens import rewrite_code_tokens
from teatree.core.modelkit.phase_words import phase_words
from teatree.core.review.code_review_wording import ticket_state_label
from teatree.dash.selectors import BadgeSpec
from teatree.dash.times import ago, due, when
from teatree.dash.written_text import written_text
from teatree.loops.plain_words import loop_sentence, loop_title, preset_sentence, preset_title

register = template.Library()
register.filter("written_text", written_text)
register.filter("phase_words", phase_words)
register.filter("when", when)
register.filter("ago", ago)
register.filter("due", due)
register.filter("loop_title", loop_title)
register.filter("loop_sentence", loop_sentence)
register.filter("preset_title", preset_title)
register.filter("preset_sentence", preset_sentence)

#: How a finished run went, as a person reads it, and the tone of its badge.
_OUTCOMES = {
    "Success": ("Done", "ok"),
    "Refusal": ("Not accepted", "warn"),
    "Crash": ("Broke off", "danger"),
    "Parked": ("Paused", "warn"),
}
#: The factory-health verdict and a finding's severity, in words; their tone is ac-ui's own for the raw value.
_VERDICTS = {"green": "Fine", "yellow": "Needs a look", "red": "Broken"}
_SEVERITIES = {"critical": "Broken", "error": "Broken", "warning": "Needs a look", "info": "Good to know"}


@register.filter
def code_spans(text: str) -> SafeString:
    """Escape *text*, then wrap each file path / dotted symbol in ``<code>``.

    Escaping happens FIRST and the only markup introduced afterwards is the
    ``<code>`` pair this filter emits, so ``mark_safe`` is sound: no caller-supplied
    character survives unescaped.
    """
    escaped = escape(text or "")
    return mark_safe(rewrite_code_tokens(escaped, lambda token: f"<code>{token}</code>"))  # noqa: S308 — input escaped above; only this filter's own <code> markup is added


@register.filter
def setting_label(name: str) -> str:
    """A readable label for a configuration or loop identifier."""
    return name.removeprefix("FACTORY_").replace("_", " ").replace("-", " ").capitalize()


@register.filter
def outcome_word(outcome: str) -> str:
    return _OUTCOMES.get(outcome, (outcome, ""))[0]


@register.filter
def outcome_tone(outcome: str) -> str:
    return _OUTCOMES.get(outcome, ("", "neutral"))[1]


@register.filter
def state_words(state: str) -> str:
    """A ticket state by its label; a state the lifecycle no longer has is its name with spaces."""
    try:
        return ticket_state_label(state)
    except ValueError:
        return state.replace("_", " ").capitalize()


@register.filter
def verdict_words(verdict: str) -> str:
    return _VERDICTS.get(str(verdict), str(verdict))


@register.filter
def severity_words(severity: str) -> str:
    return _SEVERITIES.get(str(severity), str(severity))


@register.filter
def badge_tone(badge: BadgeSpec) -> str:
    """The tone of a badge given as its parts, neutral when it names none."""
    return str(badge.get("tone") or "neutral")
