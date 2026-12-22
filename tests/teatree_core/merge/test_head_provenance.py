"""The merge keystone holds a merge for a person by where its head branch lives, never by who wrote it.

Driven through ``assert_merge_provenance_trusted`` with only the GitLab HTTP client and the visibility probe stubbed.
"""

from contextlib import AbstractContextManager
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.merge.authorization import assert_merge_provenance_trusted
from teatree.core.merge.errors import MergePreconditionError

pytestmark = pytest.mark.django_db  # ast-grep-ignore: ac-django-no-pytest-django-db

_SLUG = "acme/widget"
_IID = 120
_MR_URL = f"https://gitlab.com/{_SLUG}/-/merge_requests/{_IID}"


class _MrClient:
    def __init__(self, mr: dict[str, object]) -> None:
        self._mr = mr

    def get_json(self, endpoint: str) -> object:
        del endpoint
        return self._mr


def _gitlab_client_returning(mr: dict[str, object]) -> AbstractContextManager[object]:
    return patch("teatree.backends.gitlab.client.get_client", return_value=_MrClient(mr))


def _visibility(answer: str) -> AbstractContextManager[object]:
    return patch("teatree.hooks._repo_visibility.slug_visibility", return_value=answer)


def _mr(*, source: object, target: object, author: str = "someone-in-no-list") -> dict[str, object]:
    return {
        "source_project_id": source,
        "target_project_id": target,
        "author": {"username": author},
        "title": "a change",
        "web_url": _MR_URL,
    }


class TestTheHeadDecidesNotTheAuthor(TestCase):
    def test_a_fork_head_is_refused_with_a_reason_naming_no_author(self) -> None:
        with (
            _gitlab_client_returning(_mr(source=9, target=7, author="the-owner")),
            _visibility("PRIVATE"),
            pytest.raises(MergePreconditionError, match="fork or another project") as refused,
        ):
            assert_merge_provenance_trusted(slug=_SLUG, pr_id=_IID, host_kind="gitlab")
        assert "the-owner" not in str(refused.value)
        assert "t3 identities" not in str(refused.value)

    def test_a_same_project_head_by_an_author_in_no_list_passes_on_a_public_repository(self) -> None:
        with _gitlab_client_returning(_mr(source=7, target=7)), _visibility("PUBLIC"):
            assert assert_merge_provenance_trusted(slug=_SLUG, pr_id=_IID, host_kind="gitlab") is None

    def test_an_unreported_head_on_a_public_repository_is_refused(self) -> None:
        with (
            _gitlab_client_returning(_mr(source=None, target=7)),
            _visibility("PUBLIC"),
            pytest.raises(MergePreconditionError, match="could not report where its head branch lives") as refused,
        ):
            assert_merge_provenance_trusted(slug=_SLUG, pr_id=_IID, host_kind="gitlab")
        assert "someone-in-no-list" not in str(refused.value)

    def test_an_unreported_head_on_a_private_repository_passes(self) -> None:
        with _gitlab_client_returning(_mr(source=None, target=7)), _visibility("PRIVATE"):
            assert assert_merge_provenance_trusted(slug=_SLUG, pr_id=_IID, host_kind="gitlab") is None
