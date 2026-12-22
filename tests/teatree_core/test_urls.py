from importlib.util import find_spec

import pytest
from django.urls import Resolver404, resolve

from teatree.core.overlay import OverlayConfig


def test_slack_hook_route_is_gone() -> None:
    with pytest.raises(Resolver404):
        resolve("/hooks/slack/")
    assert find_spec("teatree.core.views.slack_webhook") is None


def test_the_gitlab_receiver_its_listener_and_its_token_getter_are_gone() -> None:
    assert resolve("/login/", urlconf="teatree.urls").url_name == "login"
    with pytest.raises(Resolver404):
        resolve("/hooks/gitlab/", urlconf="teatree.urls")
    assert find_spec("teatree.core.views._gitlab_record") is not None
    assert [find_spec(f"teatree.{name}") for name in ("core.views.gitlab_webhook", "webhook_wsgi")] == [None, None]
    assert hasattr(OverlayConfig, "get_slack_token")
    assert not hasattr(OverlayConfig, "get_gitlab_webhook_token")
