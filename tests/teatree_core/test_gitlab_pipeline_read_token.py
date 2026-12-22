import os
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree import forge_credentials
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.utils.pr_ref import PrRef
from tests._gitlab_worker_tick_fakes import ENV_TOKEN, FACTORY_SLUGS, FOREIGN_SLUG, OWNER_TOKEN, worker_tick

pytestmark = pytest.mark.usefixtures("factory_scene")


@pytest.fixture(autouse=True)
def _real_token_routing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The token each repository is read with is what these tests check, so the package's routed stub is lifted."""
    monkeypatch.setattr("teatree.core.merge.ci_rollup.resolve_slug_token", forge_credentials.resolve_slug_token)


def _checks_status(slug: str) -> str:
    return CodeHostQuery.for_ref(PrRef(slug, 577, "gitlab")).required_checks_status()


class TestAGitLabPipelineIsReadWithTheTokenOfTheOverlayOwningTheRepository(TestCase):
    def test_a_factory_merge_request_reads_green_and_failed_with_the_owner_token_never_the_bots(self) -> None:
        for slug in FACTORY_SLUGS:
            for pipeline, verdict in (("success", "green"), ("failed", "failed")):
                with self.subTest(slug=slug, pipeline=pipeline), worker_tick(pipeline) as gitlab:
                    assert _checks_status(slug) == verdict
                    assert set(gitlab.tokens_sent) == {OWNER_TOKEN}

    def test_a_routed_entry_outranks_an_exported_token_for_a_repository_an_overlay_owns(self) -> None:
        with worker_tick() as gitlab, patch.dict(os.environ, {"GITLAB_TOKEN": ENV_TOKEN}):
            assert _checks_status(FACTORY_SLUGS[0]) == "green"

        assert set(gitlab.tokens_sent) == {OWNER_TOKEN}

    def test_a_repository_no_overlay_owns_is_read_with_the_exported_token(self) -> None:
        with worker_tick() as gitlab, patch.dict(os.environ, {"GITLAB_TOKEN": ENV_TOKEN}):
            assert _checks_status(FOREIGN_SLUG) == "green"

        assert set(gitlab.tokens_sent) == {ENV_TOKEN}

    def test_a_repository_no_overlay_owns_with_no_exported_token_is_read_with_the_only_overlays_token(self) -> None:
        with worker_tick() as gitlab:
            assert _checks_status(FOREIGN_SLUG) == "green"

        assert set(gitlab.tokens_sent) == {OWNER_TOKEN}
