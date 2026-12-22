"""Every worker change goes through one driver, which hands the worker locks to the successor pod waiting for them."""

import os
import re
import shutil
import subprocess
from pathlib import Path

from teatree.deploy_layout import KUBERNETES_DIR, SINGLE_NODE_BOOTSTRAP

_ROOT = Path(__file__).resolve().parents[1]
_DRIVER = _ROOT / KUBERNETES_DIR / "worker_rollout.sh"
_BASH = shutil.which("bash") or "/bin/bash"

# A cluster whose worker successor gets ready only once the pod holding the worker locks yields them.
_FAKE_KUBECTL = """#!/bin/bash
printf '%s\\n' "$*" >>"$HOME/requests"
case "$*" in
  "get pods"*)
    printf 'Running\\tworker-%s\\ttrue\\trs-%s\\n' "$(cat "$HOME/locks")" "$(cat "$HOME/locks")"
    [ "$(cat "$HOME/template")" = "$(cat "$HOME/locks")" ] ||
      printf 'Running\\tworker-%s\\tfalse\\trs-%s\\n' "$(cat "$HOME/template")" "$(cat "$HOME/template")" ;;
  "get deployment worker"*) printf '3\\t3\\t%s' "$(cat "$HOME/template")" ;;
  "get replicaset rs-"*) printf '%s' "${3#rs-}" ;;
  "rollout restart deployment/worker") echo $(($(cat "$HOME/template") + 1)) >"$HOME/template" ;;
  "exec worker-"*" -c worker -- kill -USR1 1")
    [ "$2" = "worker-$(cat "$HOME/locks")" ] || exit 1
    cp "$HOME/template" "$HOME/locks" ;;
  "rollout status deploy/worker") [ "$(cat "$HOME/template")" = "$(cat "$HOME/locks")" ] ;;
  *) exit 97 ;;
esac
"""


def _roll(tmp_path: Path, *change: str, template: int = 1) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    (tmp_path / "template").write_text(f"{template}\n")
    (tmp_path / "locks").write_text("1\n")
    kubectl = tmp_path / "kubectl"
    kubectl.write_text(_FAKE_KUBECTL)
    kubectl.chmod(0o755)
    harness = (
        f'set -euo pipefail; . "{_DRIVER}"; worker_kubectl() {{ kubectl "$@"; }}; '
        'wait_for_rollout() { kubectl rollout status "$1"; }; roll_worker "$@"'
    )
    env = {**os.environ, "HOME": str(tmp_path), "PATH": f"{tmp_path}:{os.environ['PATH']}"}
    result = subprocess.run(
        [_BASH, "-c", harness, "roll", *change], env=env, check=False, capture_output=True, text=True
    )
    return result, (tmp_path / "requests").read_text().splitlines()


def test_a_restart_of_the_serving_worker_hands_its_locks_to_the_restarted_pod(tmp_path: Path) -> None:
    result, requests = _roll(tmp_path, "kubectl", "rollout", "restart", "deployment/worker")

    assert result.returncode == 0, result.stderr
    assert "exec worker-1 -c worker -- kill -USR1 1" in requests
    yielded = requests.index("exec worker-1 -c worker -- kill -USR1 1")
    assert (
        requests.index("rollout restart deployment/worker") < yielded < requests.index("rollout status deploy/worker")
    )
    assert (tmp_path / "locks").read_text().strip() == "2"


def test_a_successor_left_waiting_by_an_interrupted_change_gets_the_locks_on_the_next_roll(tmp_path: Path) -> None:
    result, requests = _roll(tmp_path, "true", template=2)

    assert result.returncode == 0, result.stderr
    assert "exec worker-1 -c worker -- kill -USR1 1" in requests
    assert (tmp_path / "locks").read_text().strip() == "2"


def test_a_change_that_keeps_the_worker_template_hands_nothing_over(tmp_path: Path) -> None:
    result, requests = _roll(tmp_path, "true")

    assert result.returncode == 0, result.stderr
    assert not any(line.startswith("exec ") for line in requests)


def test_the_bootstrap_changes_the_worker_only_through_the_driver() -> None:
    script = (_ROOT / SINGLE_NODE_BOOTSTRAP).read_text(encoding="utf-8")
    changes = re.search(r"^apply_changed_instance\(\) \{\n(.*?)^\}\n", script, re.MULTILINE | re.DOTALL)

    assert changes is not None
    assert "rollout restart" in changes.group(1)
    assert '"$TMP/3-workloads.yaml" "the workloads"' in changes.group(1)
    outside = script.replace(changes.group(0), "")
    assert "rollout restart" not in outside
    calls = re.findall(r"^\s*(?:roll_worker )?apply_changed_instance$", outside, re.MULTILINE)
    assert [call.strip() for call in calls] == ["apply_changed_instance", "roll_worker apply_changed_instance"]
    assert 'elif [ "$DRY" = 1 ]; then\n        apply_changed_instance\n' in outside
