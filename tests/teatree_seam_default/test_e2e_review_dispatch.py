"""An author ticket's e2e review runs the e2e-review agent with the product review layer loaded."""

import pytest

from teatree.core.modelkit.phases import subagent_for_phase

pytestmark = pytest.mark.django_db


class TestE2eReviewDispatch:
    def test_the_author_e2e_review_resolves_to_the_e2e_review_agent(self) -> None:
        assert subagent_for_phase("author", "e2e_reviewing") == "t3:e2e-review"
