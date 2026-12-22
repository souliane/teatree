"""The one way a test replaces ``time.sleep``: for its own thread only.

``time`` is one module object for the whole process, so ``patch("pkg.mod.time.sleep")`` replaces the sleep of
every thread. A thread another test left behind then loops on the mock without pausing and its calls land in
this test's recorder.
"""

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from unittest.mock import Mock, patch


@contextmanager
def sleep_recorded(side_effect: Callable[[float], object] | type[BaseException] | None = None) -> Iterator[Mock]:
    owner = threading.get_ident()
    real_sleep = time.sleep
    recorder = Mock(side_effect=side_effect)

    def sleep(seconds: float) -> None:
        if threading.get_ident() == owner:
            recorder(seconds)
        else:
            real_sleep(seconds)

    with patch.object(time, "sleep", sleep):
        yield recorder
