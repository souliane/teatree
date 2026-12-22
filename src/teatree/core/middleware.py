"""Project middleware for the teatree admin dashboard."""

import hashlib
from contextlib import AbstractContextManager, ExitStack
from typing import TYPE_CHECKING, cast
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.db import connections
from django.http import HttpResponse, HttpResponseBadRequest
from django.urls import Resolver404, resolve

from teatree import request_cache
from teatree.core.operator_auth.dashboard_roles import dashboard_role_of

if TYPE_CHECKING:
    from collections.abc import Callable

    from django.http import HttpRequest

_PUBLIC_PATHS = frozenset({"/login/", "/admin/login/", "/favicon.ico"})


class PortCookieIsolationMiddleware:
    def __init__(self, get_response: "Callable[[HttpRequest], HttpResponse]") -> None:
        self.get_response = get_response

    def __call__(self, request: "HttpRequest") -> "HttpResponse":
        host = request.get_host()
        try:
            port = urlsplit(f"//{host}").port
        except ValueError:
            return HttpResponseBadRequest("invalid Host port")
        if port is None:
            return self.get_response(request)
        suffix = hashlib.sha256(host.casefold().encode()).hexdigest()[:10]
        names = {
            settings.SESSION_COOKIE_NAME: f"{settings.SESSION_COOKIE_NAME}_{suffix}",
            settings.CSRF_COOKIE_NAME: f"{settings.CSRF_COOKIE_NAME}_{suffix}",
        }
        for base, isolated in names.items():
            request.COOKIES.pop(base, None)
            if isolated in request.COOKIES:
                request.COOKIES[base] = request.COOKIES[isolated]
        response = self.get_response(request)
        for base, isolated in names.items():
            if base not in response.cookies:
                continue
            original = response.cookies[base]
            response.cookies[isolated] = original.value
            for attribute, value in original.items():
                if value:
                    response.cookies[isolated][attribute] = value
            del response.cookies[base]
        return response


def serves_any_operator[V: Callable[..., HttpResponse]](view: V) -> V:
    vars(view)["serves_any_operator"] = True
    return view


def _may_enter_the_dashboard(request: "HttpRequest") -> bool:
    """A page marked for any operator, or a dashboard address for a person holding a role; its view guard decides."""
    try:
        match = resolve(request.path_info, getattr(request, "urlconf", None))
    except Resolver404:
        return False
    if getattr(match.func, "serves_any_operator", False) is True:
        return True
    return match.namespace == "dash" and dashboard_role_of(request.user) is not None


def login_redirect(request: "HttpRequest", login_url: str) -> HttpResponse:
    """Send the request to *login_url*; an htmx swap gets a 401 naming it, so the page navigates instead of nesting."""
    destination = redirect_to_login(request.get_full_path(), login_url=login_url)
    if request.headers.get("HX-Request") == "true":
        return HttpResponse(status=401, headers={"HX-Redirect": destination.headers["Location"]})
    return destination


class OperatorLoginRequiredMiddleware:
    """Require a staff session, or a dashboard role on a dashboard address, including redirect views."""

    def __init__(self, get_response: "Callable[[HttpRequest], HttpResponse]") -> None:
        self.get_response = get_response

    def __call__(self, request: "HttpRequest") -> "HttpResponse":
        if request.path in _PUBLIC_PATHS or request.path.startswith(("/static/", "/login/local/", "/login/oauth/")):
            return self.get_response(request)
        if request.user.is_authenticated and (request.user.is_staff or _may_enter_the_dashboard(request)):
            return self.get_response(request)
        return login_redirect(request, "/login/")


# The statement prefixes that leave the database unchanged. Anything else — an
# INSERT/UPDATE/DELETE, a raw statement, a DDL — drops the memo, so a dashboard POST
# that mutates and then re-renders in the same request reads its own writes.
_READ_ONLY_STATEMENTS = ("SELECT", "PRAGMA", "BEGIN", "SAVEPOINT", "RELEASE", "COMMIT", "ROLLBACK", "EXPLAIN")


class RequestScopedReadCacheMiddleware:
    """Memoize :func:`teatree.request_cache.cached_per_request` reads for one request.

    A dashboard render resolves the effective settings, the active preset and the loop
    table several times over — reads that cannot change while the response is being
    built. Scoping the memo to the request keeps every other entry point (the CLI, the
    loop tick, the test suite) uncached.

    Correctness comes from the SQL wrapper rather than from listing which views
    mutate: a bulk ``update()`` fires no model signal, so keying invalidation on
    the statement itself is what makes read-your-writes hold for every write path.
    """

    def __init__(self, get_response: "Callable[[HttpRequest], HttpResponse]") -> None:
        self.get_response = get_response

    def __call__(self, request: "HttpRequest") -> "HttpResponse":
        with ExitStack() as stack:
            stack.enter_context(request_cache.request_scope())
            for alias in connections:
                # Django's ``execute_wrapper`` is an unannotated ``@contextmanager``, so
                # its context-manager nature is asserted at this untyped boundary.
                scope = connections[alias].execute_wrapper(_invalidate_on_write)
                stack.enter_context(cast("AbstractContextManager[None]", scope))
            return self.get_response(request)


def _invalidate_on_write(
    execute: "Callable[..., object]",
    sql: str,
    params: object,
    *forwarded: object,
) -> object:
    """Django ``execute_wrapper``: run the statement, then drop the memo if it wrote."""
    result = execute(sql, params, *forwarded)
    if not sql.lstrip().upper().startswith(_READ_ONLY_STATEMENTS):
        request_cache.invalidate()
    return result
