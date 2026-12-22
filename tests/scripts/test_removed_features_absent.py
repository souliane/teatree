import subprocess
from collections.abc import Mapping

import pytest

from tests._ci_workflows import REPO_ROOT

SCANNED = ("src", "hooks", "deploy", "skills")
APPLIED_MIGRATIONS = ":(exclude,glob)src/teatree/*/migrations/*"
TOMBSTONES = (
    ":(exclude)src/teatree/config/declared_keys.txt",
    ":(exclude)src/teatree/config/known_settings.py",
)

REMOVED_FEATURES: Mapping[str, str] = {
    "figma": r"(^|[^a-z])figma",
    "peer forwarding": r"peer_instances|host_hop|peer[-_]forward|PeerInstance|PeerTunnel|t3 peer( |$)",
    "contribute mode": (
        r"contribute_plugin_dir|T3_CONTRIBUTE|skills/contribute|t3:contribute|contribute[ -]mode"
        r"|[`\"']contribute[`\"']|contribute=(true|false)|(set|when) .?contribute\b|\.contribute\b"
    ),
}


AMBIENT_TOKEN_NAMES = r"GH_TOKEN|GITHUB_TOKEN"
AMBIENT_TOKEN_HYGIENE: Mapping[str, str] = {
    "hooks/scripts/foreign_branch_push_git.py": 'for key in ("GH_TOKEN", "GITHUB_TOKEN")',
    "src/teatree/core/forge_pr_probe.py": 'env.pop("GITHUB_TOKEN", None)',
    "src/teatree/forge_credentials.py": 'FORGE_TOKEN_ENV_KEYS = ("GH_TOKEN", "GITHUB_TOKEN")',
}


def _is_ambient_token_hygiene(line: str) -> bool:
    path, _, text = line.partition(":")
    return AMBIENT_TOKEN_HYGIENE.get(path, "\0") in text


def _lines_matching(pattern: str) -> list[str]:
    result = subprocess.run(
        ["git", "grep", "-niIE", pattern, "--", *SCANNED, APPLIED_MIGRATIONS, *TOMBSTONES],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode in {0, 1}, result.stderr
    return result.stdout.splitlines()


@pytest.mark.parametrize("feature", sorted(REMOVED_FEATURES))
def test_no_tracked_file_names_a_removed_feature(feature: str) -> None:
    assert _lines_matching(REMOVED_FEATURES[feature]) == []


@pytest.mark.parametrize("path", sorted(AMBIENT_TOKEN_HYGIENE))
def test_each_ambient_token_name_kept_for_hygiene_is_still_carried(path: str) -> None:
    lines = _lines_matching(AMBIENT_TOKEN_NAMES)
    assert any(line.startswith(f"{path}:") and _is_ambient_token_hygiene(line) for line in lines)


def test_the_scan_finds_a_name_the_repo_still_carries() -> None:
    assert _lines_matching(r"DefaultOverlay") != []
