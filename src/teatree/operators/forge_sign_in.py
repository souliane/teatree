from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_safe

from teatree.core.operator_auth.landing import default_landing
from teatree.core.operator_auth.sign_in_forges import sign_in_page


@require_safe
def forge_sign_in(request: HttpRequest) -> HttpResponse:
    destination = request.GET.get("next", "")
    if request.user.is_authenticated and request.user.is_staff:
        allowed = url_has_allowed_host_and_scheme(
            destination, allowed_hosts={request.get_host()}, require_https=request.is_secure()
        )
        return HttpResponseRedirect(destination if allowed else default_landing())
    return sign_in_page(request, destination=destination)
