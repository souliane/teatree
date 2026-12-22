"""WSGI entry point for the teatree Django project.

``t3 admin`` serves ``teatree.wsgi:application`` under gunicorn (a production
WSGI server), so the admin no longer depends on Django's dev ``runserver``.
"""

import os
from importlib import import_module

from django.core.wsgi import get_wsgi_application

from teatree.deploy_roles import ROLE_SETTING, Role
from teatree.utils.django_bootstrap import SETTINGS_MODULE

os.environ.setdefault("DJANGO_SETTINGS_MODULE", SETTINGS_MODULE)

application = get_wsgi_application()

if os.environ.get(ROLE_SETTING) == Role.ADMIN:
    import_module("teatree.core.operator_auth.grant_refresh_worker").start()
