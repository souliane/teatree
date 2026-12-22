"""The secret writer's store on a plain cluster: a person's secret is one key of the Secret of its kind.

What the dashboard's own set-up obtains is a key of the set-up's Secret (``teatree.secret_store.secret_mounts``).

The writer patches that key through the API as its own service account; the roles that read the kind mount the
Secret whole and see the new key after the kubelet's next sync. The reply holds every key of the Secret, so only its
version is read from it, and no message built here carries a value or the reply.
"""

import base64
import os
from collections.abc import Mapping
from http import HTTPStatus

from teatree.agent_sandbox.kube_api import MERGE_PATCH, KubeApi, KubeApiError, text_at
from teatree.secret_store.secret_mounts import written_secret_holding
from teatree.secret_writer.store import StoreRefusalError

SECRETS = "/api/v1/namespaces/{namespace}/secrets"


class KubernetesSecretStore:
    def __init__(self, env: Mapping[str, str] | None = None, *, api: KubeApi | None = None) -> None:
        self._env = os.environ if env is None else env
        self._api = api

    def add(self, secret_id: str, value: str) -> str:
        try:
            holder = written_secret_holding(secret_id)
        except ValueError:
            message = "the secret id names neither one person's secret nor one a set-up stores"
            raise StoreRefusalError(message, status=HTTPStatus.BAD_REQUEST) from None
        body = {"data": {secret_id: base64.b64encode(value.encode()).decode()}}
        try:
            reply = self._cluster().call("PATCH", f"{SECRETS}/{holder}", body=body, content_type=MERGE_PATCH)
        except KubeApiError:
            message = f"the cluster refused to store the secret in {holder}"
            raise StoreRefusalError(message, status=HTTPStatus.BAD_GATEWAY) from None
        return text_at(reply, "metadata", "resourceVersion")

    def _cluster(self) -> KubeApi:
        if self._api is None:
            try:
                self._api = KubeApi.in_cluster(self._env)
            except KubeApiError:
                message = "the secret writer cannot reach the cluster as its service account"
                raise StoreRefusalError(message, status=HTTPStatus.SERVICE_UNAVAILABLE) from None
        return self._api
