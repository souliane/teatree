import io
import os
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.core.models import ConfigSetting
from teatree.credential_config import LIST_SETTING, TokenKind
from teatree.utils.secrets import SecretStoreError


class TestCredentialsCheck(TestCase):
    def setUp(self) -> None:
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        for variable in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"):
            os.environ.pop(variable, None)

    def test_nothing_configured_exits_1_with_the_instance_scope_remedy(self) -> None:
        stderr = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(stderr), pytest.raises(SystemExit) as exited:
            call_command("credentials", "check")
        assert exited.value.code == 1
        assert "instance-scope AI credential" in stderr.getvalue()
        assert "secrets set" in stderr.getvalue()
        assert "anthropic_oauth_pass_paths" in stderr.getvalue()

    def test_a_configured_entry_that_does_not_read_is_listed_and_still_fails(self) -> None:
        ConfigSetting.objects.set_value(LIST_SETTING[TokenKind.OAUTH], ["anthropic/broken/oauth"])
        output = io.StringIO()
        with (
            patch("teatree.credential_inventory.read_pass", side_effect=SecretStoreError("keyring down")),
            redirect_stdout(output),
            redirect_stderr(io.StringIO()),
            pytest.raises(SystemExit) as exited,
        ):
            call_command("credentials", "check")
        assert exited.value.code == 1
        assert "oauth store anthropic/broken/oauth unreadable" in output.getvalue()

    def test_the_check_reads_the_store_again_instead_of_trusting_the_memo(self) -> None:
        ConfigSetting.objects.set_value(LIST_SETTING[TokenKind.OAUTH], ["anthropic/work/oauth"])
        with patch("teatree.credential_inventory.read_pass", return_value="") as reads:
            for _ in range(2):
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()), pytest.raises(SystemExit):
                    call_command("credentials", "check")
        assert reads.call_count == 2
