"""Settings of the forge writer: the project's, with a request chain that carries no browser session."""

from importlib import import_module

from teatree.forge_writer.upload import MAX_REQUEST_BYTES
from teatree.utils.django_bootstrap import SESSIONLESS_MIDDLEWARE, SETTINGS_MODULE

_project = import_module(SETTINGS_MODULE)

globals().update({name: getattr(_project, name) for name in dir(_project) if name.isupper()})

ROOT_URLCONF = "teatree.forge_writer.urls"
INSTALLED_APPS = [app for app in _project.INSTALLED_APPS if app != "django.contrib.admin"]
MIDDLEWARE = list(SESSIONLESS_MIDDLEWARE)
DATA_UPLOAD_MAX_MEMORY_SIZE = MAX_REQUEST_BYTES
