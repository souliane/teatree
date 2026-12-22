"""One directive's words in full, and the message they came from, for a card too short to quote them."""

from typing import TYPE_CHECKING

from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_GET

from teatree.core.models import Directive
from teatree.dash.views.base import nav_context

if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse


@require_GET
def directive(request: "HttpRequest", directive_id: int) -> "HttpResponse":
    row = get_object_or_404(Directive.objects.select_related("source_event"), pk=directive_id)
    context = {**nav_context("dash:inbox"), "directive": row, "source": row.source_event}
    return render(request, "dash/directive.html", context)
