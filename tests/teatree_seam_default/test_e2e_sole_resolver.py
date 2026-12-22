"""With no overlay e2e repo and no ``--repo``, the external runner has no specs source."""

import pytest

from teatree.core.management.commands import _e2e_runners as runners


class TestTheOverlaySuiteIsTheOnlyResolver:
    def test_without_the_overlay_repo_there_is_no_specs_source(self) -> None:
        """The anti-vacuity control: drop the overlay's url+ref and resolution fails."""
        with (
            pytest.raises(runners.E2eSpecsResolutionError) as exc_info,
            runners.resolve_external_specs_path("", "", overlay_repo=None),
        ):
            pytest.fail("a resolver with no specs source must not yield")
        assert exc_info.value.exit_code == 1
