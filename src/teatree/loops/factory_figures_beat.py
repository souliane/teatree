import socket
from datetime import timedelta

from django.utils import timezone

from teatree.agents.live_registry import shared_registry
from teatree.core.agent_admission import headless_admission_status
from teatree.core.factory_figures import PUBLISH_INTERVAL_SECONDS, build_factory_figures
from teatree.core.models import FactoryFigures, Task
from teatree.credential_inventory import publishable_instance_credentials
from teatree.utils.thread_db import close_thread_db_connections

_PUBLISH_INTERVAL = timedelta(seconds=PUBLISH_INTERVAL_SECONDS)


def publish_factory_figures() -> None:
    try:
        worker = socket.gethostname()
        now = timezone.now()
        if FactoryFigures.objects.published_within(worker, _PUBLISH_INTERVAL, now=now):
            return
        queued = Task.objects.status_counts((Task.Status.PENDING,))[Task.Status.PENDING]
        status = headless_admission_status().as_json()
        FactoryFigures.objects.publish(
            worker,
            build_factory_figures(status, queued, now=now.timestamp(), worker=worker),
            now=now,
            instance_credentials=publishable_instance_credentials(),
            live_sessions=shared_registry().sessions(),
        )
    finally:
        close_thread_db_connections()
