"""A full disk under the secret store reaches the self-improvement finding as its cause.

Every link had a green unit test while the chain dropped the cause: the secret store
raised naming a full disk, the credential provider wrapped it, the scanner clipped it to
200 characters, and the finding read ``unknown: …reading secret '<key>'`` — nothing to
act on. Only the chain from the store read to the detector summary shows the cause
surviving the column.

The loop's ``tests/teatree_loop`` conftest fakes the forge credential for every test
beneath it, so this chain lives outside it to run the real provider.
"""

from unittest.mock import MagicMock, patch

from django.test import TestCase

from teatree import forge_credentials
from teatree.config.credential_pass_key import PassKeyResolution, PassKeySource
from teatree.core.models import ScannerFault
from teatree.core.overlays.forge_credential_provider import build_and_register
from teatree.loop.domain_jobs import _run_job
from teatree.loop.job_identity import _ScannerJob
from teatree.loop.scanners.self_pr_gitlab import ForgeSelfPrApi, GitLabSelfPrApi
from teatree.loop.scanners.self_pr_review import ClaudeSelfPrReviewScanner
from teatree.loop.self_improve.detectors.loop_health import LoopHealthDetector
from teatree.utils.secrets import SecretStoreError, use_store
from tests.secret_memory_store import MemoryStore

_PASS_KEY = "gitlab/examples/pat"


class _DiskFullStore(MemoryStore):
    def read(self, key: str) -> str | None:
        message = f"secret {key!r} could not be read: No space left on device"
        raise SecretStoreError(message)


_SLUG = "example/widgets"


class DiskFullSecretStoreFindingTests(TestCase):
    def setUp(self) -> None:
        self.addCleanup(forge_credentials.register_forge_credential_provider, forge_credentials._provider)
        overlay = MagicMock()
        overlay.config.resolve_pass_key.return_value = PassKeyResolution(
            "gitlab_token_pass_key", _PASS_KEY, PassKeySource.OVERLAY_DB
        )
        build_and_register(
            get_overlay=lambda _name=None: overlay,
            get_overlay_for_repo=lambda _repo: overlay,
            infer_overlay_for_url=lambda _slug: "owner",
            all_overlay_names=lambda: ["owner"],
            owned_repos=lambda _name: {},
        )

    def test_the_host_cause_survives_the_fault_column_and_classes_as_auth(self) -> None:
        scanner = ClaudeSelfPrReviewScanner(repos=(_SLUG,), api=ForgeSelfPrApi(gitlab=GitLabSelfPrApi()))
        job = _ScannerJob(scanner=scanner, overlay="t3-teatree")
        with (
            use_store(_DiskFullStore()),
            patch("teatree.loop.domain_jobs.notify_scanner_error"),
        ):
            _run_job(job)

        fault = ScannerFault.objects.get(scanner=job.label)
        assert fault.error_class == "auth"
        assert "No space left on device" in fault.detail
        assert "No space left on device" in LoopHealthDetector().detect()[0].summary
