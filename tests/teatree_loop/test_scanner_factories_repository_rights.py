from django.test import TestCase

from teatree.backends.github.client import GitHubCodeHost
from teatree.core.backend_factory import OverlayBackends
from teatree.loop.scanner_factories import _triage_assessor_scanner_for
from tests._declared_repos import declaring, entry
from tests._overlay_hooks import stub_overlay

REPO = "example-team/project"


class TestTriageAssessmentRepositoryRights(TestCase):
    def test_triage_assessment_checks_the_scanners_own_forge(self) -> None:
        backend = OverlayBackends(
            name="example",
            hosts=(GitHubCodeHost(token="test-token"),),
            overlay=stub_overlay(get_followup_repos=lambda: [REPO]),
        )
        for granted_forge, expected in (("github", (REPO,)), ("gitlab", ())):
            with (
                self.subTest(granted_forge=granted_forge),
                declaring(
                    entry(
                        forge,
                        REPO,
                        forge=forge,
                        actions=["read", "sweep_issues"] if forge == granted_forge else ["read"],
                    )
                    for forge in ("gitlab", "github")
                ),
            ):
                scanner = _triage_assessor_scanner_for(backend)

                assert scanner is not None
                assert scanner.repo_slugs == expected
