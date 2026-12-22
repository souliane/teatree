"""How people sign in through each forge: one description per forge, the apps configured for them, and the page."""

from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from django.http import HttpResponse
from django.shortcuts import render

from teatree.config.operator_oauth_apps import parse_operator_oauth_apps
from teatree.core.models import ConfigSetting
from teatree.core.operator_auth.grant_renewal import OperatorOAuthUnavailableError
from teatree.core.overlay_loader import get_overlay
from teatree.utils.forge import FORGE_HOSTS, GITHUB_API_URL

if TYPE_CHECKING:
    from django.http import HttpRequest


#: The platform the operator registry keys a person under, whatever forge the instance works on.
REGISTRY_PLATFORM = "gitlab"


@dataclass(frozen=True, slots=True)
class SignIn:
    """Where a forge signs a person in, hands out tokens, says who they are, and takes a grant back."""

    title: str
    authorize: str
    token: str
    profile: str
    handle_field: str
    #: What the forge must be asked for to say who the person is; empty where it says that to any signed-in app.
    login_scope: str
    approval_scope: str
    #: The forge's own address; empty takes the app's ``base_url`` (a self-hosted GitLab), else gitlab.com.
    origin: str = ""

    def base(self, app: dict[str, str]) -> str:
        return self.origin or app.get("base_url", "https://gitlab.com").rstrip("/")

    def profile_url(self, app: dict[str, str]) -> str:
        return self.profile if self.profile.startswith("https://") else f"{self.base(app)}{self.profile}"


# A GitHub App's user token carries the App's permissions whatever the scope; an OAuth App's has no refresh token.
SIGN_IN = {
    "gitlab": SignIn("GitLab", "/oauth/authorize", "/oauth/token", "/api/v4/user", "username", "read_user", "api"),
    "github": SignIn(
        "GitHub",
        "/login/oauth/authorize",
        "/login/oauth/access_token",
        f"{GITHUB_API_URL}/user",
        "login",
        "",
        "read:user",
        origin=f"https://{FORGE_HOSTS['github']}",
    ),
}


def sign_in_app(forge: str) -> dict[str, str]:
    apps = parse_operator_oauth_apps(configured_apps())
    if forge not in apps:
        raise OperatorOAuthUnavailableError(forge)
    return apps[forge]


def sign_in_forges() -> list[str]:
    """The forges people sign in through: each with a configured app; none while no app can be read."""
    try:
        return sorted(SIGN_IN.keys() & parse_operator_oauth_apps(configured_apps()).keys())
    except (ValueError, TypeError):
        return []


def sign_in_page(
    request: "HttpRequest", *, destination: str = "", refusal: str = "", status: int = HTTPStatus.OK
) -> HttpResponse:
    """The page with one button per forge; a refused sign-in comes back to it with the sentence that says why."""
    forges = [(forge, SIGN_IN[forge].title) for forge in sign_in_forges()]
    context = {"next": destination, "forges": forges, "refusal": refusal}
    return render(request, "ops/forge_sign_in.html", context, status=status)


def configured_apps() -> object:
    raw = ConfigSetting.objects.get_effective("operator_oauth_apps")
    return raw if raw is not None else {}


def sign_in_origin(forge: str) -> str:
    """The ``scheme://host`` people sign in at through *forge*; empty when no sign-in app is configured."""
    try:
        callback = urlsplit(sign_in_app(forge)["redirect_uri"])
    except (OperatorOAuthUnavailableError, ValueError, TypeError):
        return ""
    return f"{callback.scheme}://{callback.netloc}"


def login_names_an_account(forge: str) -> bool:
    """Whether an identity known by its login alone may be matched by it; else only the account's id counts.

    The operator registry keys every person as ``gitlab:<handle>``. Where the instance's forge is another one, that
    handle is the person's there, and the GitLab account of the same name may be anybody's.
    """
    return forge != REGISTRY_PLATFORM or get_overlay().config.code_host.strip() in {"", REGISTRY_PLATFORM}
