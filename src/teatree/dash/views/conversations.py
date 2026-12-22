"""Talking to the coordinator from the dashboard, which needs no chat connector."""

from typing import TYPE_CHECKING, TypedDict

from django.db import transaction
from django.http import HttpResponseForbidden
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.http import urlencode
from django.views.decorators.http import require_GET, require_POST

from teatree.config.resolution import resolved_overlay_name
from teatree.core.models import OperatorIdentity
from teatree.core.operator_auth.dashboard_roles import DashRole, dashboard_role_of
from teatree.core.owner_dm.dashboard_channel import DashboardMessaging, say
from teatree.dash import audit
from teatree.dash.chat import NEW_THREAD, ChatView, build_chat
from teatree.dash.views.base import actor, is_htmx, nav_context
from teatree.loop.owner_grant_recorder import OwnerMessage, record_owner_message
from teatree.loops.timer_reconciler import wake_slack_answer

if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse

_SECTION = "dash/sections/conversations.html"
_BODY = "dash/sections/chat.html"
#: The polled part of the section, which asks for itself alone.
_POLLED = "chat"


class ChatContext(TypedDict):
    chat: ChatView
    chat_url: str


@require_GET
def conversations(request: "HttpRequest") -> "HttpResponse":
    if not is_htmx(request):
        return render(request, "dash/conversations.html", {**nav_context("dash:inbox"), **chat_context(request)})
    template = _BODY if request.headers.get("HX-Target") == _POLLED else _SECTION
    return render(request, template, chat_context(request))


@require_POST
def conversation_say(request: "HttpRequest") -> "HttpResponse":
    if not (person := OperatorIdentity.objects.person_of_user(request.user.pk)):
        return HttpResponseForbidden("this sign-in names no registered person")
    thread = request.POST.get("thread", "").strip()
    channel = DashboardMessaging(resolved_overlay_name(None), sender=person)
    if thread and not channel.may_reply(person, thread, admin=_admin(request)):
        return HttpResponseForbidden("this conversation is not yours")
    text = request.POST.get("text", "").strip()
    if text and (said := say(text, person=person, overlay=channel.overlay, thread_ts=thread)):
        thread = thread or said.slack_ts
        order = OwnerMessage(person, said.channel, said.slack_ts, said.thread_ts, text)
        record_owner_message(overlay=channel.overlay, backend=channel, message=order)
        audit.record(actor=actor(request), action="conversation:say")
        transaction.on_commit(wake_slack_answer.enqueue, robust=True)
    if not is_htmx(request):
        return redirect(_address("dash:conversations", thread))
    return render(request, _SECTION, chat_context(request, thread or NEW_THREAD))


def _admin(request: "HttpRequest") -> bool:
    return dashboard_role_of(request.user) is DashRole.ADMIN


def _address(view: str, thread: str) -> str:
    return f"{reverse(view)}?{urlencode({'thread': thread})}" if thread else reverse(view)


def chat_context(request: "HttpRequest", thread: str = "") -> ChatContext:
    """The conversations of the signed-in person, with the one the address (or *thread*) names open."""
    person = OperatorIdentity.objects.person_of_user(request.user.pk)
    wanted = thread or request.GET.get("thread", "").strip()
    chat = build_chat(
        DashboardMessaging(resolved_overlay_name(None)),
        person,
        admin=_admin(request),
        thread=wanted,
        every=request.GET.get("older") == "1",
    )
    return {"chat": chat, "chat_url": _address("dash:conversations", wanted)}
