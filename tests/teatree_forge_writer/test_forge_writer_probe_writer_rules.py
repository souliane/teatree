"""The four rows asking whether the writer rules can hold, collected as `box probe` does, against a local GitLab."""

import ast
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote

from django.test import TestCase

from teatree.box_probe.box_probe_rows import Row, State
from teatree.forge_client.pool import api as pooled_http
from teatree.forge_writer.probe import boundary
from teatree.forge_writer.tokens import BotTokenStore
from teatree.ops.models import GitLabProject
from teatree.seam_default import overlay_settings
from tests._declared_repos import declaring
from tests._factory_store_fakes import fake_venue
from tests._forge_writer_kit import metadata_server, writer_on_socket
from tests._gitlab_ci_answers_kit import MISSING, STUB_IDS, GitLabStub, ruled_projects

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
READABLE = "forge-writer:ci-files-readable"
COVERED = "forge-writer:ci-files-covered"
CI_PATH = "forge-writer:ci-config-path"
PROJECT_IDS = "forge-writer:ruled-project-ids"
FOUR = [READABLE, COVERED, CI_PATH, PROJECT_IDS]
PRODUCT = "example-group/example-product"
FRONTEND = "example-group/example-client"
TRANSLATIONS = "example-group/example-translations"
SECRET = "bot-token"


class WriterRulesCase(TestCase):
    def setUp(self) -> None:
        self.projects = ruled_projects()
        self.stub = GitLabStub(self.projects)
        venue = self.enterContext(fake_venue())
        venue.hold(overlay_settings.GITLAB_FACTORY_BOT_TOKEN_PASS_KEY, "bot-token")
        self.api = self.enterContext(self.stub.serving())
        self.enterContext(patch.object(overlay_settings, "GITLAB_URL", self.api))
        for path, number in STUB_IDS.items():
            GitLabProject.objects.learn(number, path)

    @contextmanager
    def writer(self) -> Iterator[None]:
        store = BotTokenStore(fetch=lambda: SECRET, api=self.api)
        real_request = pooled_http.request
        with (
            writer_on_socket(tokens=store) as (socket_path, _seen, _answers),
            patch.object(pooled_http, "request", real_request),
            metadata_server(listening=False) as metadata,
            patch.dict(os.environ, {"FACTORY_FORGE_WRITER_SOCKET": socket_path, "FACTORY_METADATA_ADDRESS": metadata}),
        ):
            yield

    def rows(self, collect: Callable[[], list[Row]] = boundary.forge_writer_rows) -> dict[str, Row]:
        with self.writer():
            collected = collect()
        return {row.check: row for row in collected}


class TestTheRowsOnTheMeasuredAnswers(WriterRulesCase):
    def test_all_four_are_ok_the_closure_is_read_for_the_ruled_repositories_only_and_nothing_is_written(self) -> None:
        rows = self.rows()

        assert {check: rows[check].state for check in FOUR} == dict.fromkeys(FOUR, State.OK)
        assert self.stub.methods == {"GET"}
        read = {
            unquote(path.split("/projects/")[1].split("/")[0])
            for _method, path in self.stub.requests
            if "/repository/files/" in path
        }
        assert read == set(STUB_IDS)


class TestTheMainCiFileCannotBeRead(WriterRulesCase):
    def test_an_include_form_the_rules_cannot_read_is_red_for_its_repository_alone(self) -> None:
        self.projects[PRODUCT].files[".gitlab-ci.yml"] = "include: [ci/build.yml]\n"

        rows = self.rows()

        assert rows[READABLE].state is State.RED
        assert PRODUCT in rows[READABLE].detail
        assert "cannot read" in rows[READABLE].detail
        assert FRONTEND not in rows[READABLE].detail
        assert rows[COVERED].state is State.WARN
        assert rows[CI_PATH].state is State.OK

    def test_a_forge_that_does_not_answer_for_a_repository_is_a_warning_on_every_row_that_needs_it(self) -> None:
        self.projects[TRANSLATIONS].answers = False

        rows = self.rows()

        assert {check: rows[check].state for check in FOUR} == {
            READABLE: State.WARN,
            COVERED: State.WARN,
            CI_PATH: State.WARN,
            PROJECT_IDS: State.WARN,
        }


class TestTheClosureNamesAFileOutsideTheProtectedRow(WriterRulesCase):
    def test_a_new_local_include_is_red_and_names_the_file_and_the_repository(self) -> None:
        main = self.projects[FRONTEND].files[".gitlab-ci.yml"]
        self.projects[FRONTEND].files[".gitlab-ci.yml"] = f"{main}include:\n  - local: '.ci-new.yml'\n"
        self.projects[FRONTEND].files[".ci-new.yml"] = ""

        rows = self.rows()

        assert rows[COVERED].state is State.RED
        assert ".ci-new.yml" in rows[COVERED].detail
        assert FRONTEND in rows[COVERED].detail
        assert PRODUCT not in rows[COVERED].detail
        assert rows[READABLE].state is State.OK

    def test_a_child_pipeline_file_outside_the_row_is_red_and_names_it(self) -> None:
        self.projects[FRONTEND].files["ci/security.yml"] = "scan:\n  trigger:\n    include: ci/child.yml\n"
        self.projects[FRONTEND].files["ci/child.yml"] = ""

        rows = self.rows()

        assert rows[COVERED].state is State.RED
        assert "ci/child.yml" in rows[COVERED].detail
        assert rows[READABLE].state is State.OK

    def test_a_main_ci_file_the_default_branch_lacks_is_red(self) -> None:
        del self.projects[FRONTEND].files[".gitlab-ci.yml"]

        rows = self.rows()

        assert rows[READABLE].state is State.RED
        assert ".gitlab-ci.yml cannot be read on the default branch" in rows[READABLE].detail


class TestARepositoryDeclaredWithNoProtectedCiFiles(WriterRulesCase):
    def test_neither_its_include_closure_nor_its_configuration_path_is_red(self) -> None:
        self.projects[TRANSLATIONS].ci_config_path = ".gitlab/other-ci.yml"
        unprotected = {"name": "example-translations", "project_path": TRANSLATIONS, "protected_ci_files": []}

        with declaring([unprotected]):
            rows = self.rows()

        assert rows[COVERED].state is State.OK
        assert rows[CI_PATH].state is State.OK

    def test_the_probe_and_the_push_rule_read_the_exemption_from_one_home(self) -> None:
        readers = {
            path.relative_to(REPOSITORY_ROOT / "src").as_posix()
            for path in (REPOSITORY_ROOT / "src" / "teatree").rglob("*.py")
            if any(
                isinstance(node, ast.Call) and getattr(node.func, "id", "") == "declares_no_ci_files"
                for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
            )
        }

        assert readers == {"teatree/forge_writer/probe/writer_rules.py", "teatree/forge_writer/rules/push.py"}


class TestTheConfigurationPath(WriterRulesCase):
    def test_an_unset_path_is_the_default_and_any_other_path_is_red_naming_its_repository_alone(self) -> None:
        self.projects[PRODUCT].ci_config_path = None
        self.projects[FRONTEND].ci_config_path = ""
        self.projects[TRANSLATIONS].ci_config_path = ".gitlab/other-ci.yml"

        row = self.rows()[CI_PATH]

        assert row.state is State.RED
        assert TRANSLATIONS in row.detail
        assert ".gitlab/other-ci.yml" in row.detail
        assert PRODUCT not in row.detail
        assert FRONTEND not in row.detail

    def test_an_answer_without_the_field_is_only_a_warning(self) -> None:
        self.projects[PRODUCT].ci_config_path = MISSING

        assert self.rows()[CI_PATH].state is State.WARN


class TestARuledProjectNumberThatDoesNotResolve(WriterRulesCase):
    def test_a_number_with_no_path_row_or_a_row_for_another_path_is_red_and_names_the_repository(self) -> None:
        GitLabProject.objects.filter(path=FRONTEND).delete()
        GitLabProject.objects.filter(path=PRODUCT).delete()
        GitLabProject.objects.create(project_id=STUB_IDS[PRODUCT], path="example-group/elsewhere")

        row = self.rows()[PROJECT_IDS]

        assert row.state is State.RED
        assert FRONTEND in row.detail
        assert PRODUCT in row.detail
        assert TRANSLATIONS not in row.detail
