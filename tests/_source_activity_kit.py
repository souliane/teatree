import os
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from unittest.mock import patch

from django.test import TestCase

from teatree.config.control_database import URL_SETTING
from teatree.hooks.foreign_mr_cli import DERIVED_IDENTITIES_KEY
from tests._control_store import bound_control_store, provision_control_store


@contextmanager
def factory_logins_declared(identities: Mapping[str, Sequence[str]]) -> Generator[None]:
    """Seed the cold config store the way the box declares its own forge logins, while the block runs."""
    store = provision_control_store()
    with patch.dict(os.environ, {URL_SETTING: store.url}):
        store.set_setting(DERIVED_IDENTITIES_KEY, identities)
        try:
            yield
        finally:
            store.empty()


def declare_factory_logins(case: TestCase, identities: Mapping[str, Sequence[str]]) -> None:
    """Seed the cold config store the way the box declares its own forge logins, for this test only."""
    bound_control_store(case).set_setting(DERIVED_IDENTITIES_KEY, identities)
