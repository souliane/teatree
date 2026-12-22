import os
from types import SimpleNamespace
from unittest.mock import patch

from teatree.utils.os_login import os_login


def test_the_login_is_the_passwd_name_of_the_process_uid_whatever_the_shell_says() -> None:
    with (
        patch.dict(os.environ, {"LOGNAME": "a-borrowed-shell", "USER": "a-borrowed-shell"}),
        patch("pwd.getpwuid", return_value=SimpleNamespace(pw_name="the-admin")),
    ):
        assert os_login() == "the-admin"


def test_a_uid_with_no_passwd_entry_is_named_by_its_number_never_by_the_shell() -> None:
    with (
        patch.dict(os.environ, {"LOGNAME": "a-borrowed-shell", "USER": "a-borrowed-shell"}),
        patch("pwd.getpwuid", side_effect=KeyError("getpwuid(): uid not found")),
    ):
        assert os_login() == f"uid:{os.getuid()}"
