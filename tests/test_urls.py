"""Every route of the production URLconf requires a staff session, except the public set and a person's own pages."""

import re
from collections.abc import Iterable, Iterator
from http import HTTPStatus

from django.contrib.admindocs.views import simplify_regex
from django.contrib.auth import get_user_model
from django.http import HttpResponse
from django.test import TestCase
from django.urls import URLPattern, URLResolver, get_resolver

_PUBLIC_PATHS = frozenset({"/login/", "/admin/login/", "/favicon.ico"})
_PUBLIC_PREFIXES = ("/static/", "/login/local/", "/login/oauth/")
# A signed-in person's own pages, each answering for the caller's own operator record.
_PERSONAL_PREFIXES = ("/dash/me/",)
_REQUEST_SHAPES: dict[str, dict[str, object]] = {
    "plain": {},
    "forwarded": {"headers": {"x-forwarded-for": "127.0.0.1"}},
    "htmx": {"headers": {"hx-request": "true"}},
}


def _paths(patterns: Iterable[URLPattern | URLResolver], prefix: str = "") -> Iterator[str]:
    for entry in patterns:
        route = prefix + str(entry.pattern)
        if isinstance(entry, URLResolver):
            yield from _paths(entry.url_patterns, route)
        else:
            yield re.sub(r"<[^>]+>", "1", simplify_regex(route))


def _production_paths() -> list[str]:
    return list(dict.fromkeys(_paths(get_resolver().url_patterns)))


def _is_public(path: str) -> bool:
    return path in _PUBLIC_PATHS or path.startswith(_PUBLIC_PREFIXES)


def _is_personal(path: str) -> bool:
    return path.startswith(_PERSONAL_PREFIXES)


def _sent_to_login(response: HttpResponse) -> bool:
    destination = response.headers.get("Location") or response.headers.get("HX-Redirect", "")
    return destination.startswith("/login/?next=")


class EveryRouteRequiresAStaffSessionTestCase(TestCase):
    def test_the_sweep_reaches_the_dashboard_the_admin_and_the_login(self) -> None:
        paths = _production_paths()
        assert {"/", "/dash/board/", "/admin/", "/login/"} <= set(paths)
        assert len(paths) > 100

    def test_an_anonymous_caller_is_sent_to_login_on_every_route_outside_the_public_set(self) -> None:
        for path in _production_paths():
            for shape, extra in _REQUEST_SHAPES.items():
                with self.subTest(path=path, shape=shape):
                    response = self.client.get(path, REMOTE_ADDR="127.0.0.1", **extra)
                    assert _sent_to_login(response) is not _is_public(path)

    def test_a_signed_in_caller_without_staff_is_sent_to_login_outside_the_public_and_personal_routes(self) -> None:
        self.client.force_login(get_user_model().objects.create_user("viewer", password="x"))
        for path in _production_paths():
            if _is_personal(path):
                continue
            with self.subTest(path=path):
                assert _sent_to_login(self.client.get(path)) is not _is_public(path)

    def test_a_signed_in_caller_without_staff_or_an_operator_record_never_opens_a_personal_route(self) -> None:
        self.client.force_login(get_user_model().objects.create_user("viewer", password="x"))
        personal = [path for path in _production_paths() if _is_personal(path)]
        assert personal
        for path in personal:
            for method in (self.client.get, self.client.post):
                with self.subTest(path=path, method=method.__name__):
                    assert method(path).status_code != HTTPStatus.OK

    def test_a_staff_session_reaches_the_dashboard_and_the_admin(self) -> None:
        self.client.force_login(get_user_model().objects.create_superuser("operator", email="", password="x"))
        for path in ("/dash/board/", "/admin/"):
            with self.subTest(path=path):
                assert self.client.get(path).status_code == 200

    def test_a_staff_session_at_the_site_root_lands_on_the_dashboard(self) -> None:
        self.client.force_login(get_user_model().objects.create_superuser("operator", email="", password="x"))
        response = self.client.get("/", follow=True)
        assert [url for url, _status in response.redirect_chain] == ["/dash/", "/dash/board/"]
        assert response.status_code == 200
