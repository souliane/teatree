from unittest.mock import patch

from django.apps import apps

from teatree.core.modelkit.gate_registry import OPEN_OBLIGATION, get_resolver
from teatree.loop.scanners.event_handlers import HANDLERS
from teatree.ops.apps import OpsAppConfig
from teatree.source_activity.job_reactions import JOB_SUCCEEDED


def test_the_instance_app_takes_the_label_of_its_module() -> None:
    config = apps.get_app_config("ops")
    assert (type(config), config.name) == (OpsAppConfig, "teatree.ops")


def test_the_job_success_handler_named_at_boot_is_served() -> None:
    assert HANDLERS.lookup("gitlab", "build", "success") is JOB_SUCCEEDED


def test_a_resolver_named_at_boot_calls_the_function_it_names() -> None:
    with patch("teatree.owner_asks.obligations.is_open_obligation", return_value=True) as is_open:
        assert get_resolver(OPEN_OBLIGATION)(7) is True

    is_open.assert_called_once_with(7)
