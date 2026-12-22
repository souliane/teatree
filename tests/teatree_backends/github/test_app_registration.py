"""Registering the App writes its key and webhook secret to files by cluster id, mode 0600, and prints neither."""

import io
from pathlib import Path

import pytest
from django.core.management import call_command

from teatree.backends.github.app_registration import AppCredentials, RegistrationError
from teatree.secret_store.secret_registry import GITHUB_APP_KEY, GITHUB_APP_WEBHOOK
from tests._github_api_fake import FakeGitHub

_KEY = "an-invented-app-key-text"
_HOOK_SECRET = "an-invented-app-webhook-secret"
_CONVERSION = {
    "id": 900001,
    "slug": "example-factory",
    "client_id": "an-invented-client-id",
    "webhook_secret": _HOOK_SECRET,
    "pem": _KEY,
    "client_secret": "an-invented-client-secret",
}


def _register(out_dir: Path, *extra: str) -> str:
    fake, out = FakeGitHub(bearer=None), io.StringIO()
    fake.answer("POST", "/app-manifests/an-invented-code/conversions", _CONVERSION, status=201)
    with fake.serving():
        call_command(
            "github_app", "register", "--code", "an-invented-code", "--out-dir", str(out_dir), *extra, stdout=out
        )
    return out.getvalue()


def test_the_exchange_writes_each_secret_to_its_cluster_id_readable_by_its_owner_and_prints_none(
    tmp_path: Path,
) -> None:
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    printed = _register(out_dir)

    key, hook = out_dir / GITHUB_APP_KEY.ids.cluster, out_dir / GITHUB_APP_WEBHOOK.ids.cluster
    assert (key.read_text(encoding="utf-8"), hook.read_text(encoding="utf-8")) == (f"{_KEY}\n", f"{_HOOK_SECRET}\n")
    assert {path.stat().st_mode & 0o777 for path in (key, hook)} == {0o600}
    assert sorted(path.name for path in out_dir.iterdir()) == sorted([key.name, hook.name])
    assert "900001" in printed
    assert not any(secret in printed for secret in (_KEY, _HOOK_SECRET, "an-invented-client-secret"))


def test_an_existing_secret_file_is_kept_unless_replacing_is_asked(tmp_path: Path) -> None:
    (tmp_path / GITHUB_APP_KEY.ids.cluster).write_text("kept\n", encoding="utf-8")

    with pytest.raises(SystemExit):
        _register(tmp_path)
    assert (tmp_path / GITHUB_APP_KEY.ids.cluster).read_text(encoding="utf-8") == "kept\n"

    _register(tmp_path, "--replace")
    assert (tmp_path / GITHUB_APP_KEY.ids.cluster).read_text(encoding="utf-8") == f"{_KEY}\n"


@pytest.mark.parametrize("missing", ["id", "pem", "webhook_secret", "slug"])
def test_a_conversion_answer_that_lacks_what_the_factory_keeps_is_refused(missing: str) -> None:
    with pytest.raises(RegistrationError):
        AppCredentials.from_conversion({key: value for key, value in _CONVERSION.items() if key != missing})
