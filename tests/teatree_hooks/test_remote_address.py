"""A remote's address is read in one parse, and an address two readings could split names nothing."""

import pytest

from teatree.hooks.remote_address import RemoteAddress, network_address, slug_for_remote_url


@pytest.mark.parametrize(
    "remote",
    [
        "https://evil.example#@github.com/owner/repo",
        "https://github.com/owner/repo?ref=main",
        "https://user@github.com@evil.example/owner/repo.git",
        "git@github.com@evil.example:owner/repo.git",
    ],
)
def test_an_address_two_readings_could_split_has_no_slug(remote: str) -> None:
    assert slug_for_remote_url(remote) == ""


@pytest.mark.parametrize(
    ("remote", "slug"),
    [
        ("git@github.com:owner/repo.git", "github.com/owner/repo"),
        ("https://github.com@evil.example/owner/repo.git", "evil.example/owner/repo"),
        ("../x.git", "../x"),
    ],
)
def test_every_other_address_keeps_its_slug(remote: str, slug: str) -> None:
    assert slug_for_remote_url(remote) == slug


@pytest.mark.parametrize(
    "remote", ["file:///srv/repo.git", "file://host/r.git", "file://github.com/o/r.git", "foo://forge.example/o/r.git"]
)
def test_a_scheme_that_reaches_no_network_host_has_no_slug(remote: str) -> None:
    assert slug_for_remote_url(remote) == ""


@pytest.mark.parametrize(
    "remote",
    [
        "file:///abs/repo.git",
        "file://host/repo.git",
        "file://files.example/owner/repo.git",
        "foo://forge.example/o/r.git",
    ],
)
def test_a_remote_git_does_not_send_to_a_network_host_has_no_address(remote: str) -> None:
    assert network_address(remote) is None


@pytest.mark.parametrize("scheme", ["https", "http", "ssh", "git", "git+ssh", "ssh+git"])
def test_each_scheme_git_sends_to_its_host_names_that_host(scheme: str) -> None:
    assert network_address(f"{scheme}://forge.example/owner/repo.git") == RemoteAddress("forge.example", "owner/repo")
