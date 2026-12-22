"""Cleanup evidence identifies the uploaded bytes at one run-relative path."""

from pathlib import Path

from teatree.core.evidence.capture_receipts import CaptureVersion


def test_replacing_a_capture_invalidates_its_upload_version(tmp_path: Path) -> None:
    root = tmp_path / "42" / ".t3-cache" / "artifacts"
    shot = root / "one" / "proof.png"
    other = root / "two" / "proof.png"
    for path in (shot, other):
        path.parent.mkdir(parents=True)
        path.write_bytes(b"first")

    before = CaptureVersion.read(shot)
    sibling = CaptureVersion.read(other)
    assert before is not None
    assert sibling is not None
    assert before.key != sibling.key
    assert before.still_current()

    shot.write_bytes(b"later")
    after = CaptureVersion.read(shot)
    assert after is not None
    assert after.key != before.key
    assert not before.still_current()


def test_a_file_outside_the_capture_cache_and_a_link_cannot_be_released(tmp_path: Path) -> None:
    external = tmp_path / "notes.txt"
    external.write_text("keep me")
    link = tmp_path / "42" / ".t3-cache" / "artifacts" / "notes.txt"
    link.parent.mkdir(parents=True)
    link.symlink_to(external)

    assert CaptureVersion.read(external) is None
    assert CaptureVersion.read(link) is None
