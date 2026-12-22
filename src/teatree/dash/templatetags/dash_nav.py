"""The dashboard's navigation: a few places in the top bar, each with its pages, trimmed to what the person may open."""

from collections.abc import Iterable
from dataclasses import dataclass

from django import template
from django.urls import NoReverseMatch, reverse

from teatree.core.operator_auth.dashboard_roles import dashboard_role_of
from teatree.dash.access_policy import POLICY, Policy
from teatree.dash.waiting_cards import cards_waiting_for

register = template.Library()

_NAMESPACE = "dash:"
_INBOX = "dash:inbox"
_SKILLS = "dash:skills"


@dataclass(frozen=True, slots=True)
class NavPage:
    label: str
    href: str
    current: bool
    count: int = 0
    counted: str = ""


@dataclass(frozen=True, slots=True)
class NavBar:
    links: tuple[tuple[str, str, int, str], ...]
    current: str
    place: str = ""
    pages: tuple[NavPage, ...] = ()
    signed_in_as: str = ""
    sign_out: str = ""


def _href(name: str) -> str:
    try:
        return reverse(name)
    except NoReverseMatch:
        return ""


def _readable(user: object, items: Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
    if user is None:
        return list(items)
    role = dashboard_role_of(user)
    return [
        (name, label)
        for name, label in items
        if not name.startswith(_NAMESPACE)
        or (role is not None and role >= POLICY.get(name.removeprefix(_NAMESPACE), Policy()).read)
    ]


@register.simple_tag(takes_context=True)
def dash_nav(context: template.Context) -> NavBar:
    """The places for ``ac_app_shell`` and, when the open page has neighbours in its place, those pages."""
    user = getattr(context.get("request"), "user", None)
    active = str(context.get("nav_active", ""))
    waiting = context.get("cards_waiting")
    counts = {
        _INBOX: (sum(map(len, cards_waiting_for(user))) if waiting is None else waiting, "waiting for your answer"),
        _SKILLS: (context.get("skills_collision_count", 0), "skill name collisions"),
    }
    links: list[tuple[str, str, int, str]] = []
    current, place, pages = "", "", ()
    for label, items in context.get("nav_places") or ():
        served = [(name, text, href) for name, text in _readable(user, items) if (href := _href(name))]
        if not served:
            continue
        first, _text, first_href = served[0]
        links.append((label, first_href, *counts.get(first, (0, ""))))
        if active in {name for name, _text, _href_ in served}:
            current, place = first_href, label
            pages = tuple(
                NavPage(text, href, name == active, *counts.get(name, (0, ""))) for name, text, href in served
            )
    return NavBar(
        tuple(links),
        current,
        place,
        pages if len(pages) > 1 else (),
        (user.get_full_name() or user.get_username()) if getattr(user, "is_authenticated", False) else "",
        _href("admin:logout"),
    )
