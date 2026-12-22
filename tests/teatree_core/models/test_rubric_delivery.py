"""A criterion grade names its repository by the key every remote of that repository reads as."""

import pytest

from teatree.core.models.rubric_delivery import repository_key


@pytest.mark.parametrize(
    "address",
    [
        "git@gitlab.com:team/client.git",
        "https://gitlab.com/team/client",
        "https://GitLab.com/Team/Client.git",
        "ssh://git@gitlab.com:22/team/client.git",
    ],
)
def test_every_remote_of_one_repository_reads_as_one_key(address: str) -> None:
    assert repository_key(address) == repository_key("https://gitlab.com/team/client.git") != ""


@pytest.mark.parametrize("address", ["team/client", "/srv/git/team/client", "file:///srv/git/team/client", ""])
def test_an_address_naming_no_forge_repository_has_no_key(address: str) -> None:
    assert repository_key(address) == ""


def test_a_key_reads_back_as_itself() -> None:
    key = repository_key("git@gitlab.com:Team/Client.git")

    assert repository_key(key) == key
