from collections.abc import Callable

from django.contrib import messages
from django.contrib.auth import logout
from django.http import HttpRequest, HttpResponse

from teatree.core.middleware import login_redirect
from teatree.operators.operator_link import registry_ends_sign_in

_REFUSAL = "Your entry in the operator registry is inactive or gone. The owner reactivates it, then you sign in again."

_LOGIN_URL_NAME = "login"


class ActiveOperatorMiddleware:
    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if request.user.is_authenticated and registry_ends_sign_in(request.user):
            logout(request)
            messages.error(request, _REFUSAL)
            return login_redirect(request, _LOGIN_URL_NAME)
        return self.get_response(request)
