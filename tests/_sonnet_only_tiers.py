"""A tier map that ships Sonnet alone, so a test can name a Claude family no tier ships."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import cast
from unittest.mock import patch

from teatree.config.registries import COLD_SETTINGS

SONNET = "claude-sonnet-5-5"


@contextmanager
def sonnet_only_tiers() -> Iterator[None]:
    defaults = cast("dict[str, str]", COLD_SETTINGS["agent_tier_models"].default)
    with patch.dict(defaults, dict.fromkeys(("frontier", "balanced", "cheap"), SONNET)):
        yield
