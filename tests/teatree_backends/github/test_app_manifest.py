"""The App's manifest writes pull requests alone, asks for the deliveries the receiver takes, and names its route."""

import pytest

from teatree.backends.github import app_manifest
from teatree.backends.github.app_manifest import WRITE_ALLOWED, ManifestError, build_manifest, checked_hook_url
from teatree.core.intake.github_events import HOOK_EVENTS

_HOOK = "https://hooks.example.invalid/hooks/github/"


def test_the_app_writes_its_pull_requests_and_reads_everything_else() -> None:
    manifest = build_manifest(name="example-factory", hook_url=_HOOK, redirect_url=_HOOK)

    assert {"pull_requests"} == WRITE_ALLOWED
    assert {name for name, access in manifest["default_permissions"].items() if access == "write"} == WRITE_ALLOWED
    assert sorted(manifest["default_events"]) == sorted(HOOK_EVENTS)
    assert (manifest["url"], manifest["public"]) == ("https://hooks.example.invalid", False)


def test_a_write_the_table_does_not_allow_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    planted = app_manifest.Permission("contents", "write", "write files", ("push",))
    monkeypatch.setattr(app_manifest, "PERMISSIONS", (*app_manifest.PERMISSIONS, planted))

    with pytest.raises(ManifestError, match="contents: write access is never granted"):
        build_manifest(name="example-factory", hook_url=_HOOK, redirect_url=_HOOK)


@pytest.mark.parametrize(
    "url",
    [
        "http://hooks.example.invalid/hooks/github/",
        "https:///hooks/github/",
        "https://hooks.example.invalid/hooks/gitlab/",
        "https://hooks.example.invalid/hooks/github/?x=1",
    ],
)
def test_a_hook_address_that_is_not_the_receiver_s_github_route_over_https_is_refused(url: str) -> None:
    with pytest.raises(ManifestError):
        checked_hook_url(url)


def test_a_permission_without_a_capability_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    unexplained = app_manifest.Permission("actions", "read", "   ")
    monkeypatch.setattr(app_manifest, "PERMISSIONS", (*app_manifest.PERMISSIONS, unexplained))
    with pytest.raises(ManifestError, match="actions: no capability row"):
        build_manifest(name="example-factory", hook_url=_HOOK, redirect_url=_HOOK)
