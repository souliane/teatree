"""The forge writer's WSGI application; as it boots it loads the bot tokens and publishes the GitHub read tokens."""

import os
from importlib import import_module

from django.core.wsgi import get_wsgi_application

os.environ["DJANGO_SETTINGS_MODULE"] = "teatree.forge_writer.settings"

application = get_wsgi_application()

# Imported only now: the views reach models, which need the app registry the setup above has just filled.
import_module("teatree.forge_writer.views").bot_tokens().refresh_soon()
import_module("teatree.forge_writer.github_read_tokens").PUBLISHER.start()
