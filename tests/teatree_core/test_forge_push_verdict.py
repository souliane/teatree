"""Whether a branch's merge request waits on its CI definition, read from git; what cannot be read holds it."""

import subprocess
from pathlib import Path
from unittest.mock import patch

from django.core.exceptions import ImproperlyConfigured

from teatree.core.forge_push_verdict import ci_definition_pending


def test_a_registry_that_cannot_be_read_holds_the_merge_request() -> None:
    with patch("teatree.core.forge_push_verdict.sandbox", side_effect=ImproperlyConfigured("no overlays")):
        assert ci_definition_pending("/no/checkout", "factory/1-x")


def test_a_branch_whose_tip_cannot_be_read_holds_the_merge_request(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)

    with patch("teatree.core.forge_push_verdict.sandbox", return_value=object()):
        assert ci_definition_pending(str(tmp_path), "factory/1-missing")
