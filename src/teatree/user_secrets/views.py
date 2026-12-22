from http import HTTPStatus
from typing import TYPE_CHECKING

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from teatree.core.middleware import serves_any_operator
from teatree.dash.views.base import error_page, nav_context
from teatree.ops.models import Operator, UserSecret
from teatree.ops.models.user_secret import UserSecretError
from teatree.secret_store.user_secret_ids import LABELLED_KINDS, USER_KINDS, UserSecretIdError
from teatree.secret_writer.client import SecretWriterError
from teatree.user_secrets import connect, personal_slack
from teatree.user_secrets.guides import guide_for
from teatree.user_secrets.token_check import CheckResult, check

if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse


_NOBODY_REGISTERED = (
    "This sign-in belongs to nobody TeaTree knows, so it keeps no secrets for it. "
    "An admin registers you with: t3 teatree operators invite <handle>"
)


class PlugForm(forms.Form):
    kind = forms.ChoiceField(choices=[(kind, kind) for kind in USER_KINDS])
    label = forms.CharField(max_length=64, required=False)
    value = forms.CharField(widget=forms.PasswordInput)


def _own_operator(request: "HttpRequest") -> Operator:
    return get_object_or_404(Operator, user=request.user, active=True)


@serves_any_operator
@login_required
@sensitive_post_parameters("value")
@sensitive_variables("form", "plugged")
@require_http_methods(["GET", "POST"])
def secrets_view(request: "HttpRequest") -> "HttpResponse":
    operator = Operator.objects.filter(user=request.user, active=True).first()
    if operator is None:
        return error_page(request, _NOBODY_REGISTERED, back="dash:inbox", status=HTTPStatus.NOT_FOUND)
    form = PlugForm(request.POST or None)
    tested: dict[str, CheckResult] = {}
    if form.is_valid() and request.POST.get("action") == "test":
        tested[form.cleaned_data["kind"]] = check(
            form.cleaned_data["kind"], form.cleaned_data["value"], handle=operator.gitlab_handle
        )
    elif form.is_valid():
        plugged = form.cleaned_data
        try:
            row = UserSecret.objects.plug(
                operator, plugged["kind"], plugged["label"], plugged["value"], by=request.user.get_username()
            )
        except (UserSecretIdError, UserSecretError, SecretWriterError) as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, f"Plugged {row.container_id} (fingerprint {row.fingerprint}).")
            return redirect("user-secrets")
    rows = list(operator.user_secrets.all())
    kinds = [
        {
            "kind": kind,
            "labelled": kind in LABELLED_KINDS,
            "rows": [row for row in rows if row.kind == kind],
            "present": any(row.kind == kind and row.state == UserSecret.State.ACTIVE for row in rows),
            "guide": guide_for(kind),
            "tested": tested.get(kind),
            "connect": connect.connector_for(kind),
        }
        for kind in USER_KINDS
    ]
    context = {"handle": operator.gitlab_handle, "kinds": kinds, "form": form}
    return render(request, "ops/user_secrets.html", {**nav_context("user-secrets"), **context})


@serves_any_operator
@login_required
@require_POST
def remove_view(request: "HttpRequest", pk: int) -> "HttpResponse":
    operator = _own_operator(request)
    row = get_object_or_404(UserSecret, pk=pk, operator=operator)
    revoked = personal_slack.revoke_at_slack(operator) if row.kind == "slack" else None
    row.remove()
    outcome = {
        None: "revoke its token where it was issued",
        True: "Slack revoked it",
        False: "Slack did not confirm the revoke",
    }
    messages.success(request, f"Removed {row.container_id}; {outcome[revoked]}.")
    return redirect("user-secrets")


def _connector(kind: str) -> connect.Connector:
    if (connector := connect.connector_for(kind)) is None:
        raise Http404(kind)
    return connector


def _callback_uri(request: "HttpRequest", kind: str) -> str:
    return request.build_absolute_uri(reverse("user-secret-connect-callback", args=[kind]))


@serves_any_operator
@login_required
@require_POST
def connect_view(request: "HttpRequest", kind: str) -> "HttpResponse":
    connector, operator = _connector(kind), _own_operator(request)
    try:
        url, pending = connect.authorize(connector, operator_pk=operator.pk, redirect_uri=_callback_uri(request, kind))
    except connect.ConnectError as exc:
        messages.error(request, str(exc))
        return redirect("user-secrets")
    request.session[connect.PENDING_KEY] = pending
    return redirect(url)


@serves_any_operator
@login_required
@sensitive_variables("token")
@require_GET
def connect_callback_view(request: "HttpRequest", kind: str) -> "HttpResponse":
    connector, operator = _connector(kind), _own_operator(request)
    pending = request.session.pop(connect.PENDING_KEY, None)
    if not connect.accepts(pending, connector, operator_pk=operator.pk, state=request.GET.get("state", "")):
        messages.error(request, f"This {connector.title} answer is not one this page asked for: start again.")
        return redirect("user-secrets")
    if error := request.GET.get("error"):
        messages.error(request, f"{connector.title} did not connect: {error}")
        return redirect("user-secrets")
    try:
        token = connect.exchange(connector, request.GET.get("code", ""), _callback_uri(request, kind))
    except connect.ConnectError as exc:
        messages.error(request, f"{connector.title} did not connect: {exc}")
        return redirect("user-secrets")
    checked = check(kind, token, handle=operator.gitlab_handle)
    if not checked.ok:
        messages.error(request, f"{connector.title} gave a token that does not work: {checked.detail}")
        return redirect("user-secrets")
    try:
        row = UserSecret.objects.plug(operator, kind, "", token, by=request.user.get_username())
    except (UserSecretIdError, UserSecretError, SecretWriterError) as exc:
        messages.error(request, str(exc))
        return redirect("user-secrets")
    messages.success(request, f"Connected {connector.title} as {checked.who} (fingerprint {row.fingerprint}).")
    return redirect("user-secrets")
