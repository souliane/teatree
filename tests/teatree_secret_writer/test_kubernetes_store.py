import base64
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import cast

import pytest

from teatree.agent_sandbox.kube_api import MERGE_PATCH, Document, KubeApi, KubeApiError
from teatree.secret_store.user_secret_ids import user_secret_id
from teatree.secret_writer.kubernetes_store import KubernetesSecretStore
from teatree.secret_writer.store import StoreRefusalError

VALUE = "synthetic-user-token-4f1c"


@dataclass
class FakeCluster:
    refusal: str = ""
    calls: list[tuple[str, str, object, str]] = field(default_factory=list)

    def call(self, method: str, path: str, *, body: Document | None = None, content_type: str = "") -> Document:
        self.calls.append((method, path, body, content_type))
        if self.refusal:
            raise KubeApiError(self.refusal)
        return {"metadata": {"resourceVersion": "42"}, "data": {"someone-else": "c2VjcmV0"}}


def _store(cluster: FakeCluster) -> KubernetesSecretStore:
    return KubernetesSecretStore({}, api=cast("KubeApi", cluster))


@pytest.mark.parametrize(
    ("kind", "label", "secret"),
    [
        ("gitlab", None, "factory-personal-gitlab"),
        ("claude", "work", "factory-personal-claude"),
        ("gitlab-consent", None, "factory-personal-gitlab-consent"),
    ],
)
def test_a_persons_secret_is_one_key_of_the_secret_of_its_kind(kind: str, label: str | None, secret: str) -> None:
    cluster = FakeCluster()
    secret_id = user_secret_id(kind, "ada", label)

    version = _store(cluster).add(secret_id, VALUE)

    assert version == "42"
    assert cluster.calls == [
        (
            "PATCH",
            f"/api/v1/namespaces/{{namespace}}/secrets/{secret}",
            {"data": {secret_id: base64.b64encode(VALUE.encode()).decode()}},
            MERGE_PATCH,
        )
    ]


def test_the_github_sign_in_app_s_secret_goes_to_the_set_up_s_secret_never_the_instance_s() -> None:
    cluster = FakeCluster()

    _store(cluster).add("factory-github-oauth-client-secret", VALUE)

    assert [path for _method, path, _body, _type in cluster.calls] == [
        "/api/v1/namespaces/{namespace}/secrets/factory-sign-in"
    ]


@pytest.mark.parametrize(
    ("secret_id", "cluster", "status"),
    [
        ("factory-gitlab-bot-token", FakeCluster(), HTTPStatus.BAD_REQUEST),
        (user_secret_id("slack", "ada"), FakeCluster(refusal=f"denied {VALUE}"), HTTPStatus.BAD_GATEWAY),
        (user_secret_id("slack", "ada"), None, HTTPStatus.SERVICE_UNAVAILABLE),
    ],
)
def test_a_refusal_names_no_value(secret_id: str, cluster: FakeCluster | None, status: HTTPStatus) -> None:
    store = KubernetesSecretStore({}) if cluster is None else _store(cluster)

    with pytest.raises(StoreRefusalError) as refused:
        store.add(secret_id, VALUE)

    assert refused.value.status == status
    assert VALUE not in str(refused.value)
