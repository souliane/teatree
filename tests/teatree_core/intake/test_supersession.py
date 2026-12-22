"""A pending event waits behind a newer one of the same subject, read by its forge's own version, on either forge."""

from django.test import TestCase

from teatree.core.intake.supersession import stale_reason
from teatree.core.models import IncomingEvent
from teatree.types import RawAPIDict

_SUBJECTS: dict[str, tuple[str, str, RawAPIDict, RawAPIDict]] = {
    IncomingEvent.Source.GITLAB: (
        "merge_request",
        "object_attributes",
        {"updated_at": "2026-12-01 10:00:00 UTC"},
        {"updated_at": "2026-12-01 10:05:00 UTC"},
    ),
    IncomingEvent.Source.GITHUB: (
        "pull_request",
        "pull_request",
        {"updated_at": "2026-12-01T10:00:00Z"},
        {"updated_at": "2026-12-01T10:05:00Z"},
    ),
}


class TestANewerEventOfTheSameSubjectSupersedes(TestCase):
    def _pending(self, source: str, key: str, version: RawAPIDict) -> IncomingEvent:
        event_name, holder, _older, _newer = _SUBJECTS[source]
        return IncomingEvent.objects.create(
            source=source,
            idempotency_key=f"{source}:{key}",
            event_name=event_name,
            channel_ref="example-owner/example-repo",
            thread_ref="7",
            payload_json={holder: version},
        )

    def test_the_older_waits_and_the_newer_is_handled_on_each_forge(self) -> None:
        for source, (_event, _holder, older_version, newer_version) in _SUBJECTS.items():
            with self.subTest(source=source):
                older = self._pending(source, "older", older_version)
                newer = self._pending(source, "newer", newer_version)

                assert stale_reason(older) == f"incoming event {newer.pk} of the same subject is newer"
                assert stale_reason(newer) is None

    def test_an_event_its_forge_reads_no_version_of_is_handled(self) -> None:
        event = IncomingEvent.objects.create(
            source=IncomingEvent.Source.GITHUB, idempotency_key="github:push", event_name="push", thread_ref="main"
        )

        assert stale_reason(event) is None
