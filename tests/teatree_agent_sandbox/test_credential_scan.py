"""The push scan runs the image's own gitleaks wrapper under the image's own rules."""

from teatree.agent_sandbox import credential_scan
from teatree.deploy_layout import IMAGE_SRC_DIR, RUNTIME_DOCKERFILE
from tests._ci_workflows import image_path_of


def test_the_wrapper_and_the_rules_are_files_of_the_image_tree() -> None:
    missing = [path for path in credential_scan.IMAGE_TREE_FILES if not (credential_scan.IMAGE_TREE / path).is_file()]

    assert missing == []
    assert credential_scan.WRAPPER == credential_scan.IMAGE_TREE / credential_scan.WRAPPER_PATH


def test_the_image_carries_every_file_the_gate_reads_from_its_tree() -> None:
    carried = {path: image_path_of(path, RUNTIME_DOCKERFILE) for path in credential_scan.IMAGE_TREE_FILES}

    assert carried == {path: f"{IMAGE_SRC_DIR}/{path}" for path in credential_scan.IMAGE_TREE_FILES}
