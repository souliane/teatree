"""A code host one test caches is gone when the next test of the same worker starts."""

from collections.abc import Iterator

import pytest

from teatree.backends.gitlab.client import GitLabCodeHost
from teatree.core import backend_factory
from teatree.core.backend_factory import code_host_from_overlay, reset_backend_caches
from teatree.seam_default.credentials import FACTORY_OVERLAY
from tests._forge_write_kit import TOKEN


@pytest.fixture(scope="module", autouse=True)
def an_earlier_test_cached_a_code_host() -> Iterator[GitLabCodeHost]:
    host = GitLabCodeHost(token=TOKEN)
    backend_factory._code_host_cache[FACTORY_OVERLAY] = host
    yield host
    reset_backend_caches()


def test_the_next_test_is_not_served_the_cached_code_host(an_earlier_test_cached_a_code_host: GitLabCodeHost) -> None:
    assert code_host_from_overlay(FACTORY_OVERLAY) is not an_earlier_test_cached_a_code_host
