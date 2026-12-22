"""GitLab events reach the factory only through the Pub/Sub relay: the in-cluster receiver and its token stay gone."""

import pytest
from django.urls import Resolver404, resolve

from teatree.secret_store import secret_registry
from teatree.secret_store.secret_registry import REGISTRY, SecretStore

_REMOVED_ID = "factory-gitlab-webhook-token"


def test_the_project_urlconf_serves_no_gitlab_receiver() -> None:
    assert resolve("/login/", urlconf="teatree.urls") is not None
    with pytest.raises(Resolver404):
        resolve("/hooks/gitlab/", urlconf="teatree.urls")


def test_the_receiver_token_has_no_registry_row_and_no_deployed_secret_id() -> None:
    cluster_ids = secret_registry.secret_ids(SecretStore.CLUSTER)

    assert "factory-gitlab-bot-token" in cluster_ids
    assert _REMOVED_ID not in cluster_ids
    assert [secret.label for secret in REGISTRY if secret.label == "gitlab/webhook-token"] == []
