"""Settings of the webhook receiver: the project's, serving the hook routes alone, with no browser session."""

import os
from importlib import import_module

from teatree.utils.django_bootstrap import SESSIONLESS_MIDDLEWARE, SETTINGS_MODULE
from teatree.webhook_receiver.config import FORGES_SETTING, MAX_DELIVERY_BYTES, served_forges

_project = import_module(SETTINGS_MODULE)

globals().update({name: getattr(_project, name) for name in dir(_project) if name.isupper()})

ROOT_URLCONF = "teatree.webhook_receiver.urls"
INSTALLED_APPS = [app for app in _project.INSTALLED_APPS if app != "django.contrib.admin"]
MIDDLEWARE = list(SESSIONLESS_MIDDLEWARE)
DATA_UPLOAD_MAX_MEMORY_SIZE = MAX_DELIVERY_BYTES
WEBHOOK_FORGES = served_forges(os.environ.get(FORGES_SETTING, ""))
# It holds no forge credential: a stored delivery wakes the worker, which reacts; here only an unstored one wakes loops.
FACTORY_HANDLE_EVENTS_IN_PROCESS = False
