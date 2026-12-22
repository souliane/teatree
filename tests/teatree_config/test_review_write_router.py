import os
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.db import DEFAULT_DB_ALIAS, connections
from django.test import SimpleTestCase

from teatree.config.control_database import URL_SETTING
from teatree.config.review_write_router import ReviewConfigWriteRouter
from teatree.config.write_authority import CONFIG_WRITE_PHASE_ENV, LIVE_DATABASE_REFUSAL
from teatree.core.models import ConfigSetting, ConfigSettingChange, Ticket
from tests._database_url import database_url_of


def _url_of_the_default_connection() -> str:
    settings = connections[DEFAULT_DB_ALIAS].settings_dict
    return database_url_of({**settings, "USER": "someone", "PASSWORD": "pw"})


class TestReviewConfigWriteRouter(SimpleTestCase):
    def test_a_review_writing_the_config_tables_of_the_live_database_is_refused(self) -> None:
        with patch.dict(
            os.environ, {CONFIG_WRITE_PHASE_ENV: "reviewing", URL_SETTING: _url_of_the_default_connection()}
        ):
            for model in (ConfigSetting, ConfigSettingChange):
                with (
                    self.subTest(model=model.__name__),
                    self.assertRaisesMessage(ValidationError, LIVE_DATABASE_REFUSAL),
                ):
                    ReviewConfigWriteRouter.db_for_write(model)

    def test_other_tables_other_databases_and_other_phases_are_left_to_the_default(self) -> None:
        live = _url_of_the_default_connection()
        cases = {
            "other table": ({CONFIG_WRITE_PHASE_ENV: "reviewing", URL_SETTING: live}, Ticket),
            "other database": ({CONFIG_WRITE_PHASE_ENV: "reviewing", URL_SETTING: f"{live}_other"}, ConfigSetting),
            "coding phase": ({CONFIG_WRITE_PHASE_ENV: "coding", URL_SETTING: live}, ConfigSetting),
        }
        for case, (env, model) in cases.items():
            with self.subTest(case), patch.dict(os.environ, env):
                assert ReviewConfigWriteRouter.db_for_write(model) is None
