"""Disabling a live-control seam must turn its named nodes red, and the same nodes must be green with the seam intact."""
# test-path: cross-cutting — runs live-control nodes in a child pytest; teatree.quality only builds its environment.

import os
import subprocess
import sys
from pathlib import Path

import pytest

from teatree.quality.pytest_resource_contract import nested_pytest_env
from tests._live_control_proof_matrix_kit import controls_of, load_matrix, target_nodes
from tests._live_control_seam_off import SEAM_OFF_ENV

REPO = Path(__file__).resolve().parents[2]
CONTROLS = controls_of(load_matrix(REPO / "tests" / "fixtures" / "moved" / "live-control" / "proof-matrix.toml"))


def run_targets(targets: list[str], seam_off: str | None) -> subprocess.CompletedProcess[str]:
    env = nested_pytest_env(PYTHONPATH=os.pathsep.join(filter(None, [str(REPO), os.environ.get("PYTHONPATH")])))
    env.pop(SEAM_OFF_ENV, None)
    if seam_off is not None:
        env[SEAM_OFF_ENV] = seam_off
    command = [sys.executable, "-m", "pytest", "-q", "-rf", "--color=no", "-p", "no:cacheprovider", "-p", "no:tach"]
    command += ["-p", "tests._live_control_seam_off", *targets]
    return subprocess.run(command, cwd=REPO, env=env, capture_output=True, text=True, timeout=300, check=False)


@pytest.mark.integration
@pytest.mark.timeout(600)
@pytest.mark.parametrize("control", CONTROLS, ids=[str(control["id"]) for control in CONTROLS])
def test_disabling_the_seam_turns_its_nodes_red_and_the_intact_seam_keeps_them_green(
    control: dict[str, object],
) -> None:
    targets = target_nodes(control)
    seam_off = f"{control['seam']}:{control['disable']}"

    intact = run_targets(targets, None)
    disabled = run_targets(targets, seam_off)

    assert intact.returncode == 0, (
        f"{control['id']}: the nodes are not green with the seam intact\n{intact.stdout[-1500:]}"
    )
    assert disabled.returncode == 1, (
        f"{control['id']}: exit {disabled.returncode} with the seam disabled is a broken control, not a red node\n"
        f"{disabled.stdout[-1500:]}{disabled.stderr[-500:]}"
    )
    assert all(f"FAILED {target}" in disabled.stdout for target in targets), disabled.stdout[-1500:]
