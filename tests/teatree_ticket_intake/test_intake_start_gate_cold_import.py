"""The dashboard reads the skipped starts through the start gate, so the gate must not load the agent runtime."""

import subprocess
import sys
import textwrap


def test_importing_the_start_gate_leaves_the_agent_sdk_unloaded() -> None:
    probe = textwrap.dedent(
        """
        import os
        import sys
        import django
        os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tests.django_settings")
        django.setup()
        assert "claude_agent_sdk" not in sys.modules, "django.setup() already loads the agent SDK"
        import teatree.ticket_intake.intake_start_gate
        assert "claude_agent_sdk" not in sys.modules, "the start gate loads the agent SDK"
        """
    )
    result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=False)

    assert result.returncode == 0, result.stderr[-2000:]
