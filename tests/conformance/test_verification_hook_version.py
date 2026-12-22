"""The gate verifier and image build use the same lock reader."""

from teatree.deploy_layout import IMAGE_DIR
from tests.conformance._src_tree import REPO_ROOT, SRC_DIR


def test_the_runtime_image_installs_the_version_the_verifier_reads() -> None:
    reader = SRC_DIR / "utils/locked_version.py"
    image = REPO_ROOT / IMAGE_DIR
    dockerfile = (image / "Dockerfile.base").read_text()
    assert f"COPY {reader.relative_to(REPO_ROOT).as_posix()} /build/locked_version.py" in dockerfile
    assert "/build/locked_version.py /build/uv.lock prek)" in dockerfile
    assert '"prek==$prek_version"' in dockerfile
    assert "teatree.utils.locked_version import" in (SRC_DIR / "cli/verify_gates.py").read_text()
    assert not (image / "locked-version.sh").exists()
