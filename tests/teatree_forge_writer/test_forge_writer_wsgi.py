"""The writer's worker starts loading its tokens as it boots, so a write never has to wait for the first read."""

import importlib
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from teatree.forge_writer.github_read_tokens import ReadTokenPublisher
from teatree.forge_writer.tokens import BotTokenStore
from teatree.forge_writer.views import bot_tokens

WSGI_MODULE = "teatree.forge_writer.wsgi"


def test_importing_the_wsgi_module_starts_one_token_load_behind_the_worker_boot() -> None:
    sys.modules.pop(WSGI_MODULE, None)
    bot_tokens.cache_clear()
    try:
        with (
            patch.dict("os.environ"),
            patch.object(BotTokenStore, "refresh_soon") as started,
            patch.object(ReadTokenPublisher, "start") as published,
        ):
            module = importlib.import_module(WSGI_MODULE)
    finally:
        bot_tokens.cache_clear()
        sys.modules.pop(WSGI_MODULE, None)

    started.assert_called_once_with()
    published.assert_called_once_with()
    assert callable(module.application)


# Gunicorn imports the module in a fresh interpreter that has no DJANGO_SETTINGS_MODULE, and the writer's compose
# environment does not set one. The child stops before the token load reaches gcloud: only the import is under test.
_GUNICORN_IMPORT = (
    "import os, threading\n"
    "threading.Thread.start = lambda self: None\n"
    "import teatree.forge_writer.wsgi as wsgi\n"
    "assert callable(wsgi.application)\n"
    "os._exit(0)\n"
)


def test_a_fresh_interpreter_imports_the_wsgi_module_the_way_gunicorn_does(tmp_path: Path) -> None:
    environment = {name: value for name, value in os.environ.items() if name != "DJANGO_SETTINGS_MODULE"}
    environment |= {
        "FACTORY_ROLE": "forge-writer",
        "FACTORY_DEBUG": "0",
        "FACTORY_SECRET_KEY": "a-key-of-one-boot-" + "0" * 40,
        "FACTORY_FORGE_WRITER_STATE_DIR": str(tmp_path),
        "HOME": str(tmp_path),
    }

    started = subprocess.run(
        [sys.executable, "-I", "-c", _GUNICORN_IMPORT],
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert started.returncode == 0, started.stderr[-2000:]
