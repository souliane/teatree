"""Shared nav context, request helpers and cross-page write policy for the dash views."""

import socket
from http import HTTPStatus
from typing import TYPE_CHECKING, TypedDict

from django.contrib.staticfiles import finders
from django.shortcuts import render

from teatree.core.overlay_loader import get_overlay

if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse

type NavItem = tuple[str, str]

#: The places of the top bar and the pages in each: a page is (url name, label), and a place opens on its first page.
NAV_PLACES: tuple[tuple[str, tuple[NavItem, ...]], ...] = (
    ("Inbox", (("dash:inbox", "Inbox"),)),
    ("Board", (("dash:board", "Pull requests"), ("dash:board_lifecycle", "Tickets"))),
    ("Live", (("dash:live", "Live"),)),
    ("Health", (("dash:health", "Health"),)),
    (
        "More",
        (
            ("dash:loops", "Loops"),
            ("dash:presets", "Schedule"),
            ("dash:sessions", "Sessions"),
            ("dash:requests", "Requests"),
            ("dash:cycle_time", "Cycle time"),
            ("dash:settings", "Settings"),
            ("dash:skills", "Skills"),
            ("dash:interchange", "Import / export"),
            ("user-secrets", "My secrets"),
        ),
    ),
)
NAV_ITEMS: tuple[NavItem, ...] = tuple(item for _place, items in NAV_PLACES for item in items)

#: The phrase an operator must type to write a safety-posture key — one gesture whether the
#: key is edited on the settings page or arrives inside an uploaded dump.
SAFETY_CONFIRM_PHRASE = "change-safety-posture"


class NavContext(TypedDict):
    nav_places: tuple[tuple[str, tuple[NavItem, ...]], ...]
    nav_active: str
    instance_label: str
    brand_logo: str | None
    skills_collision_count: int


def brand_logo() -> str | None:
    """The header mark's static path, or ``None`` when no static finder resolves it.

    An overlay or operator naming a file this checkout does not carry gets a header with
    no mark — the wordmark alone — rather than a broken image, and never a 500.
    """
    configured = get_overlay().config.brand_logo
    return configured if configured and finders.find(configured) else None


def dashboard_title() -> str:
    """The active overlay's brand name for the header and browser title; empty keeps the layout's own name."""
    return get_overlay().config.brand_title


def instance_label() -> str:
    """Which BOX this dashboard is: teatree runs on several machines whose dashboards are otherwise identical."""
    return socket.gethostname()


def nav_context(active: str, *, skills_collision_count: int = 0) -> NavContext:
    """Nav bar context: the places and their pages, which page is open, which box this is, and its mark."""
    return {
        "nav_places": NAV_PLACES,
        "nav_active": active,
        "instance_label": instance_label(),
        "brand_logo": brand_logo(),
        "skills_collision_count": skills_collision_count,
    }


def is_htmx(request: "HttpRequest") -> bool:
    """Whether htmx issued this request — the fragment/document fork every mutation takes."""
    return request.headers.get("HX-Request") == "true"


def error_page(
    request: "HttpRequest", reason: str, *, back: str, status: int = HTTPStatus.BAD_REQUEST
) -> "HttpResponse":
    """A refusal a reader can leave: the reason, the nav, and a link back to *back*.

    The pre-htmx path answered a plain-text 400 with no layout and no link, so a
    refused write stranded the operator on a white page with only the back button.
    """
    context = {**nav_context(back), "reason": reason, "back": back, "back_label": _nav_label(back)}
    return render(request, "dash/error.html", context, status=status)


def _nav_label(url_name: str) -> str:
    return next((label for name, label in NAV_ITEMS if name == url_name), "the dashboard")


def actor(request: "HttpRequest") -> str:
    """The audit actor for a request — the authenticated username, else ``anonymous``."""
    user = getattr(request, "user", None)
    if user is not None and user.is_authenticated:
        return user.get_username()
    return "anonymous"
