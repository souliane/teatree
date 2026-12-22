import pytest

from teatree.instance_packages import INSTANCE_DIRS
from tests._factory_owned import FACTORY_OWNED_DIRS, FACTORY_OWNED_FILES, REPO_ROOT, is_factory_owned
from tests.conformance._src_tree import src_modules


@pytest.mark.parametrize(
    ("path", "owned"),
    [
        ("src/teatree/seam_default/overlay.py", True),
        ("src/teatree/ops/apps.py", True),
        ("src/teatree/credential_dispatch.py", True),
        ("tests/teatree_quality/test_ci_core_suite.py", True),
        ("docs/local-stacks.md", True),
        ("docs/vertex.md", False),
        ("docs/google_tokens.md", False),
        ("scripts/hooks/derive_plugin_hooks.py", False),
        ("scripts/hooks/scan-pushed-commits.py", True),
        ("src/teatree/core/models/ticket.py", False),
        ("src/teatree/operator_link.py", False),
        ("skills/code/SKILL.md", False),
        ("docs/blueprint/configuration.md", False),
        ("scripts/hooks/check_module_health.py", False),
    ],
)
def test_the_factory_owned_paths_are_exactly_the_overlay_and_host_trees(path: str, *, owned: bool) -> None:
    assert is_factory_owned(path) is owned
    assert is_factory_owned(REPO_ROOT / path) is owned


def test_a_path_outside_the_repository_is_never_factory_owned() -> None:
    assert not is_factory_owned("/tmp/elsewhere/src/teatree/ops/x.py")


def test_every_listed_factory_owned_path_still_exists() -> None:
    assert [
        path for path in (*FACTORY_OWNED_DIRS, *sorted(FACTORY_OWNED_FILES)) if not (REPO_ROOT / path).exists()
    ] == []


def test_the_shared_source_walk_reads_core_and_skips_the_overlay() -> None:
    walked = {path.relative_to(REPO_ROOT).as_posix() for path, _ in src_modules()}

    assert "src/teatree/core/models/ticket.py" in walked
    assert not [path for path in walked if path.startswith(tuple(f"{directory}/" for directory in INSTANCE_DIRS))]
