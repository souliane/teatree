"""The webhook receiver's WSGI application; it serves the hook routes of the forges FACTORY_WEBHOOK_FORGES names."""

import os

from django.core.wsgi import get_wsgi_application

os.environ["DJANGO_SETTINGS_MODULE"] = "teatree.webhook_receiver.settings"

application = get_wsgi_application()
