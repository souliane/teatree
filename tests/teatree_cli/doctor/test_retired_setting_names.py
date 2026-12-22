"""``t3 doctor`` fails while the environment still sets a name on the retired prefix, and names the new one."""

import io
from contextlib import redirect_stdout

import pytest

from teatree.cli.doctor.checks_environment import _check_no_retired_setting_names
from teatree.setting_prefix import RETIRED_PREFIX


def _run() -> tuple[bool, str]:
    out = io.StringIO()
    with redirect_stdout(out):
        ok = _check_no_retired_setting_names()
    return ok, out.getvalue()


def test_a_retired_name_fails_the_doctor_naming_its_new_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(f"{RETIRED_PREFIX}GENERATION", "0" * 40)

    ok, said = _run()

    assert (ok, said.startswith("FAIL"), f"{RETIRED_PREFIX}GENERATION is now FACTORY_GENERATION" in said) == (
        False,
        True,
        True,
    )


def test_the_current_names_pass_it_silently() -> None:
    assert _run() == (True, "")
