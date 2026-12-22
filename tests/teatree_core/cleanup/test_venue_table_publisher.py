"""The publisher a pod runs beside its work: it answers from the pod's real ``/proc`` and needs no Django."""

import os
import subprocess
import sys
from pathlib import Path

from teatree.config import clone_root
from teatree.core.cleanup.peer_tables import own_pod_name, read_fresh
from tests._process_table_venue import child_working_in

_PUBLISHER = "teatree.core.cleanup.venue_table_publisher"


def test_the_module_answers_a_request_from_the_real_proc_with_no_django_settings(tmp_path: Path) -> None:
    worked_in = tmp_path / "worked-in"
    worked_in.mkdir()
    environment = {
        **{name: value for name, value in os.environ.items() if name != "DJANGO_SETTINGS_MODULE"},
        "T3_WORKSPACE_DIR": str(clone_root()),
    }

    with child_working_in(worked_in):
        publisher = subprocess.Popen([sys.executable, "-P", "-m", _PUBLISHER], env=environment)
        try:
            reading = read_fresh((own_pod_name(),), wait_seconds=30)
        finally:
            publisher.kill()
            publisher.wait(timeout=5)

    assert reading.refusals == ()
    (answered,) = reading.tables
    assert str(worked_in.resolve()) in answered.paths
    assert answered.usable


def test_its_poll_loads_no_django_settings_where_the_image_names_a_settings_module(tmp_path: Path) -> None:
    environment = {
        **{name: value for name, value in os.environ.items() if name != "T3_WORKSPACE_DIR"},
        "DJANGO_SETTINGS_MODULE": "teatree.settings",
        "HOME": str(tmp_path),
    }
    poll = "import sys; from teatree.core.cleanup import peer_tables; peer_tables.requested_generation(); "
    poll += "print('teatree.settings' in sys.modules)"

    polled = subprocess.run(
        [sys.executable, "-P", "-c", poll], env=environment, capture_output=True, text=True, check=False
    )

    assert (polled.returncode, polled.stdout.strip()) == (0, "False"), polled.stderr
