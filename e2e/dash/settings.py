"""Django settings for the /dash/ e2e lane.

Derives from ``teatree.settings``, the project config, then forces DEBUG on (so
``live_server``'s staticfiles finder serves the vendored CSS/JS/fonts without a
collectstatic step) and the PostgreSQL server ``FACTORY_TEST_DB_URL`` names, where the lane
creates and drops a scratch database of its own (it holds no control data). Only UPPERCASE
names (Django's setting convention) are copied, so there is no ``import *`` and nothing suppressed.
"""

import os
from importlib import import_module
from uuid import uuid4

from tests.pg_engine.databases import databases_of_the_test_url

# The project settings refuse to boot with FACTORY_DEBUG off and no deploy key; this scratch lane runs with DEBUG on.
os.environ["FACTORY_DEBUG"] = "1"
_base = import_module("teatree.settings")

globals().update({name: value for name, value in vars(_base).items() if name.isupper()})

DEBUG = True
DATABASES = databases_of_the_test_url()
DATABASES["default"]["CONN_MAX_AGE"] = 0
if os.environ.get("T3_VISUAL_QA_PORT"):
    DATABASES["default"]["TEST"] = {"NAME": f"teatree_visual_qa_{uuid4().hex}"}
# ``live_server`` serves /static/ from the staticfiles finders directly; WhiteNoise
# is redundant here and warns about the uncollected STATIC_ROOT, which the suite's
# ``filterwarnings=error`` would turn into a hard error.
MIDDLEWARE = [middleware for middleware in _base.MIDDLEWARE if "whitenoise" not in middleware.lower()]
# The scratch server holds no real data and binds loopback only, so its browser is signed in as the seeded operator.
MIDDLEWARE.insert(
    MIDDLEWARE.index("teatree.core.middleware.OperatorLoginRequiredMiddleware"),
    "e2e.dash.scratch_login.ScratchOperatorLoginMiddleware",
)
