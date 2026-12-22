"""Run the PostgreSQL pod's actual readiness command against a private data directory."""

import os
import subprocess
import time
from pathlib import Path

import pytest
import yaml

from teatree.config.control_storage import VOLUME_SAMPLE, volume_free
from teatree.deploy_layout import POSTGRES_COMPONENT_DIR

MANIFEST = Path(__file__).resolve().parents[2] / POSTGRES_COMPONENT_DIR / "postgres.yaml"


def _probe(directory: Path, *, ready: bool) -> subprocess.CompletedProcess[str]:
    documents = list(yaml.safe_load_all(MANIFEST.read_text()))
    stateful = next(doc for doc in documents if doc["kind"] == "StatefulSet")
    command = stateful["spec"]["template"]["spec"]["containers"][0]["readinessProbe"]["exec"]["command"]
    executable = directory / "pg_isready"
    executable.write_text(f"#!/bin/sh\nexit {0 if ready else 2}\n")
    executable.chmod(0o755)
    return subprocess.run(
        command,
        env={**os.environ, "PATH": f"{directory}:{os.environ['PATH']}", "PGDATA": str(directory)},
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_postgres_pod_publishes_an_available_space_sample(tmp_path: Path) -> None:
    (tmp_path / VOLUME_SAMPLE).parent.mkdir()
    assert _probe(tmp_path, ready=True).returncode == 0
    sampled_at, free_kib = map(int, (tmp_path / VOLUME_SAMPLE).read_text().split())
    assert abs(time.time() - sampled_at) < 60
    assert free_kib >= 0


def test_a_failed_readiness_check_does_not_refresh_an_old_sample(tmp_path: Path) -> None:
    stats = tmp_path / "pg_stat_tmp"
    stats.mkdir()
    old = stats / "teatree-volume"
    old.write_text("0 10")
    assert _probe(tmp_path, ready=False).returncode == 2
    assert old.read_text() == "0 10"


def test_an_unwritable_sample_does_not_change_readiness(tmp_path: Path) -> None:
    assert _probe(tmp_path, ready=True).returncode == 0


@pytest.mark.parametrize(
    ("sample", "expected"),
    [
        ("100 8192", "8 MiB"),
        ("100 0", "0 MiB"),
        ("0 8192", "unavailable"),
        ("121 8192", "unavailable"),
        ("100 bad", "unavailable"),
        (None, "unavailable"),
    ],
)
def test_only_fresh_valid_samples_report_free_space(sample: str | None, expected: str) -> None:
    assert volume_free(sample, now=120) == expected
