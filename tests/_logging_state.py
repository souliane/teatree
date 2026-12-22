"""Put every logger back as a test found it after the test applied a logging configuration."""

import logging
from collections.abc import Iterator
from contextlib import contextmanager

type _LoggerState = tuple[int, list[logging.Handler], bool, bool]
_UNTOUCHED: _LoggerState = (logging.NOTSET, [], True, False)


def _loggers() -> list[logging.Logger]:
    known = logging.root.manager.loggerDict.values()
    return [logging.root, *(logger for logger in known if isinstance(logger, logging.Logger))]


@contextmanager
def logging_tree_restored() -> Iterator[None]:
    saved = {logger: (logger.level, list(logger.handlers), logger.propagate, logger.disabled) for logger in _loggers()}
    kept = {handler for _level, handlers, _propagate, _disabled in saved.values() for handler in handlers}
    try:
        yield
    finally:
        for logger in _loggers():
            level, handlers, propagate, disabled = saved.get(logger, _UNTOUCHED)
            for handler in logger.handlers:
                if handler not in kept:
                    handler.close()
            logger.handlers[:] = handlers
            logger.setLevel(level)
            logger.propagate, logger.disabled = propagate, disabled
