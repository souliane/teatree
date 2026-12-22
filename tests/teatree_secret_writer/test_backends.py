import pytest

from teatree.secret_store.factory_secrets import GCP_PROJECT_SETTING
from teatree.secret_writer.backends import BACKEND_SETTING, Backend, google_writer_account
from teatree.secret_writer.kubernetes_store import KubernetesSecretStore


@pytest.mark.parametrize(
    ("configured", "backend"),
    [
        (None, Backend.KUBERNETES),
        (" ", Backend.KUBERNETES),
        ("kubernetes", Backend.KUBERNETES),
        ("google", Backend.GOOGLE),
    ],
)
def test_the_store_is_the_cluster_unless_google_is_named(configured: str | None, backend: Backend) -> None:
    env = {} if configured is None else {BACKEND_SETTING: configured}

    assert Backend.configured(env) is backend


def test_an_unknown_store_is_refused() -> None:
    with pytest.raises(ValueError, match=BACKEND_SETTING):
        Backend.configured({BACKEND_SETTING: "vault"})


def test_the_cluster_store_is_built_without_a_cluster_to_reach() -> None:
    assert isinstance(Backend.KUBERNETES.store(), KubernetesSecretStore)


def test_the_google_store_needs_the_venues_project(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(GCP_PROJECT_SETTING, raising=False)

    with pytest.raises(ValueError, match="project"):
        google_writer_account()
