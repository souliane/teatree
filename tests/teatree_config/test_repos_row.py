"""The ``repos`` row: what each repository carries, what is refused when written, and the views derived from it."""

import ast
import io
import json
from contextlib import redirect_stdout
from pathlib import Path

import pytest

from teatree.config import cold_reader, repos_row
from teatree.config.closed_projects import refuses_project
from teatree.config.cold_reader import SettingRead
from teatree.config.overlay_code_defaults import cold_bot_authored_repo_slugs
from teatree.config.registries import REGISTRY_KEYS, REGISTRY_SETTINGS
from teatree.config.repos_row import (
    REPOS_SETTING,
    UNREADABLE_EXIT,
    DeclaredReposError,
    DeclaredReposUnreadableError,
    RepoAction,
    parse_row,
    projects_allowing,
)
from teatree.forge_writer.rules.ruled import is_ruled_project
from teatree.forge_writer.user_fallback import outside_factory_repositories
from teatree.forge_writes.bot_authored_repos import bot_authored_slugs
from teatree.seam_default.repos import declared_repos, repo_review_for_slug
from tests._declared_repos import BOT_ACTIONS, RULED_ACTIONS, entry, pin_row, row_of

FACTORY = "example-group/tooling/example-factory"
PRODUCT = "example-group/example-product"
CLIENT = "example-group/example-client"

ROW = row_of(
    entry(
        "example-factory",
        FACTORY,
        actions=list(BOT_ACTIONS),
        closed=True,
        closed_exempt_issues=[7],
    ),
    entry(
        "example-product",
        PRODUCT,
        default_branch="master",
        review="review",
        product_workflow=True,
        actions=list(RULED_ACTIONS),
        protected_ci_files=[".gitlab-ci.yml"],
        merge_train=True,
        ci_dump_glob="ci/schema-dump.*sql.gz",
        test_database_env="PRODUCT_TEST_DB_URL",
    ),
    entry(
        "example-client",
        CLIENT,
        review="review",
        product_workflow=True,
        actions=list(RULED_ACTIONS),
        owner_merge=True,
        mandatory_e2e=True,
    ),
    factory_repo="example-factory",
    review_channels={"review": "C0REVIEW"},
    engineering_review_channel="review",
    variant_aliases={"short": "longer"},
    trackers={"tracker": {"project_path": "example-group/tracker", "routes": {"ui": "example-client"}}},
)


class TestTheRowIsTheTable:
    @pytest.fixture(autouse=True)
    def _row(self, monkeypatch: pytest.MonkeyPatch) -> None:
        pin_row(monkeypatch, ROW)

    def test_a_colleague_repository_is_known_only_for_a_path_that_names_a_project(self) -> None:
        row = repos_row.declared_row()

        assert row.colleague_repository_when_read(PRODUCT) is True
        assert row.colleague_repository_when_read(FACTORY) is False
        assert row.colleague_repository_when_read("") is None
        assert row.colleague_repository_when_read("/") is None

    def test_every_view_comes_from_the_row(self) -> None:
        table = declared_repos()

        assert table.names == ("example-client", "example-factory", "example-product")
        assert table.factory_project == FACTORY
        assert table.followup_project_paths == (CLIENT, PRODUCT)
        assert projects_allowing(RepoAction.WRITE_AS_BOT, forge="gitlab") == frozenset({FACTORY})
        assert table.row.protected_ci_by_project == {PRODUCT: frozenset({".gitlab-ci.yml"}), CLIENT: frozenset()}
        assert table.owner_merge_project_paths == (CLIENT,)
        assert table.merge_train_project_paths == (PRODUCT,)
        assert table.mandatory_e2e_project_paths == (CLIENT,)
        assert table.closed_projects == {FACTORY: (7,)}
        assert table.ci_dump_globs == {PRODUCT: "ci/schema-dump.*sql.gz"}
        assert table.test_database_envs == {PRODUCT: "PRODUCT_TEST_DB_URL"}
        assert table.tracker_by_name["tracker"].routes == (("ui", "example-client"),)
        assert table.row.tenant_of("short") == "longer"

    def test_a_factory_reviewed_repository_is_asked_in_the_engineering_channel_on_a_personal_instance(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FACTORY_DEPLOYMENT_MODE", "personal")

        assert repo_review_for_slug(FACTORY) == declared_repos().review_channel

    def test_a_factory_reviewed_repository_stays_with_the_factory_on_a_company_instance(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FACTORY_DEPLOYMENT_MODE", "company")

        assert repo_review_for_slug(FACTORY) is not declared_repos().review_channel
        assert repo_review_for_slug(PRODUCT) == declared_repos().review_channel

    @pytest.mark.parametrize(
        ("path", "declared"),
        [
            ("example-group/tracker", True),
            (" Example-Group/Tracker/ ", True),
            ("example-group/tracker.git", True),
            (PRODUCT, False),
            ("", False),
        ],
    )
    def test_a_tracker_project_is_declared_however_its_path_is_spelled(self, path: str, *, declared: bool) -> None:
        assert repos_row.declares_tracker(path) is declared


class TestAnInvalidRowNamesTheEntry:
    @pytest.mark.parametrize(
        ("change", "named"),
        [
            ({"surprise": True}, "unknown key(s) surprise"),
            ({"review": "nowhere"}, "review 'nowhere'"),
            ({"protected_ci_files": [".gitlab-ci.yml"]}, "requires change_ci to be absent"),
            ({"closed_exempt_issues": [3]}, "closed repository only"),
            ({"project_path": "not a path"}, "project_path 'not a path'"),
            ({"owner_merge": "yes"}, "owner_merge must be true or false"),
            ({"ci_dump_glob": "/srv/schema-dump.sql.gz"}, "ci_dump_glob '/srv/schema-dump.sql.gz'"),
            ({"ci_dump_glob": "ci/../schema-dump.sql.gz"}, "ci_dump_glob 'ci/../schema-dump.sql.gz'"),
            ({"ci_dump_glob": 3}, "ci_dump_glob must be a non-empty text"),
            ({"test_database_env": "PATH"}, "test_database_env 'PATH' is not the name"),
            ({"test_database_env": "test_db_url"}, "test_database_env 'test_db_url' is not the name"),
            ({"database": {"steps": {}}}, "reference must be a non-empty text"),
            ({"database": {"reference": "ref-{tenant}"}}, "the only placeholder is {variant}"),
            ({"database": {"reference": "ref", "snapshot_tool": "other"}}, "unknown key(s) snapshot_tool"),
            ({"database": {"reference": "ref", "steps": {"seed": "manage.py seed"}}}, "steps must be a table of"),
            ({"database": {"reference": "ref", "steps": {"django-migrate": ["manage.py"]}}}, "django-migrate is the"),
            ({"database": {"reference": "ref", "migrate_env": {"DATABASE_URL": "x"}}}, "DATABASE_URL names the"),
            ({"database": {"reference": "ref", "steps": {"Seed it": ["manage.py"]}}}, "step name 'Seed it'"),
        ],
    )
    def test_a_bad_repository_entry(self, change: dict[str, object], named: str) -> None:
        row = row_of({**entry("broken", "example-group/broken"), **change})

        with pytest.raises(DeclaredReposError, match="repository 'broken'") as raised:
            parse_row(row)

        assert named in str(raised.value)

    def test_a_declared_database_names_its_reference_per_variant(self) -> None:
        seed = ["manage.py", "seed"]
        declared = {
            "reference": "ref-{variant}",
            "migrate_env": {"QUEUE": "q"},
            "steps": {"seed": seed},
        }
        (repo,) = parse_row(row_of(entry("backend", "example-group/backend", database=declared))).repositories

        assert repo.database is not None
        assert repo.database.reference_for("acme") == "ref-acme"
        assert dict(repo.database.migrate_env) == {"QUEUE": "q"}
        assert repo.database.steps == (("seed", tuple(seed)),)

    @pytest.mark.parametrize(
        ("repository", "found"),
        [
            ("backend", True),
            ("Example-Group/Backend.git", True),
            ("other-group/backend", False),
            ("/home/someone/workspace/backend", False),
        ],
    )
    def test_a_database_is_found_by_the_repository_name_or_its_project_and_no_other(
        self, repository: str, *, found: bool
    ) -> None:
        declared = {"reference": "ref-{variant}"}
        row = parse_row(row_of(entry("backend", "example-group/backend", database=declared)))

        assert (row.with_database(repository) is not None) is found

    def test_a_variant_is_read_as_its_tenant(self) -> None:
        row = parse_row(row_of(variant_aliases={"brand-b": "brand-a"}))

        assert (row.tenant_of("brand-b"), row.tenant_of("brand-c")) == ("brand-a", "brand-c")

    def test_a_factory_repository_that_is_not_declared(self) -> None:
        with pytest.raises(DeclaredReposError, match="instance factory_repo 'ghost'"):
            parse_row({"instance": {"factory_repo": "ghost"}, "repositories": {}})

    @pytest.mark.parametrize("prefix", ["factory", "a/b/", "/", "two words/", "-x/", 3])
    def test_a_branch_namespace_that_is_not_one_ref_component_is_refused(self, prefix: object) -> None:
        with pytest.raises(DeclaredReposError, match="instance branch_prefix"):
            parse_row({"instance": {"branch_prefix": prefix}, "repositories": {}})

    def test_the_declared_branch_namespace_is_read(self) -> None:
        assert parse_row({"instance": {"branch_prefix": "factory/"}, "repositories": {}}).branch_prefix == "factory/"
        assert parse_row({"repositories": {}}).branch_prefix == ""

    def test_the_setting_refuses_the_row_before_it_is_stored(self) -> None:
        assert REPOS_SETTING in REGISTRY_KEYS
        with pytest.raises(DeclaredReposError):
            REGISTRY_SETTINGS[REPOS_SETTING].parse({"repositories": {"half": {}}})

    def test_no_row_declares_nothing(self) -> None:
        assert parse_row(None).repositories == ()


class TestTheRowReaderForAProcessWithoutTheStoreDriver:
    def test_it_prints_the_row(self, monkeypatch: pytest.MonkeyPatch) -> None:
        pin_row(monkeypatch, ROW)
        out = io.StringIO()

        with redirect_stdout(out):
            assert repos_row.main() == 0

        assert json.loads(out.getvalue()) == ROW

    def test_it_exits_apart_when_the_store_cannot_be_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        pin_row(monkeypatch, None, readable=False)

        assert repos_row.main() == UNREADABLE_EXIT


class TestAStoreThatCannotBeReadIsNeverReadAsNoRepositories:
    @pytest.fixture(autouse=True)
    def _unreadable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        pin_row(monkeypatch, None, readable=False)

    def test_the_repository_table_refuses(self) -> None:
        with pytest.raises(DeclaredReposUnreadableError, match="could not be read"):
            declared_repos()

    def test_the_factory_s_own_repositories_refuse_instead_of_answering_none(self) -> None:
        with pytest.raises(DeclaredReposUnreadableError):
            bot_authored_slugs()
        with pytest.raises(DeclaredReposUnreadableError):
            outside_factory_repositories({PRODUCT})

    def test_the_protective_readers_keep_their_own_answer(self) -> None:
        assert refuses_project(PRODUCT)
        assert is_ruled_project(PRODUCT)
        assert cold_bot_authored_repo_slugs() is None


_DIRECT_READERS = {
    "teatree/config/repos_row.py",
    "teatree/config/overlay_code_defaults.py",
    "teatree/forge_writer/rules/ruled.py",
}


def test_only_the_readers_with_a_protective_answer_read_the_row_without_the_refusal() -> None:
    """Every other reader goes through ``readable_declared_row``, so an unread store never reads as declaring none."""
    source = Path(repos_row.__file__).resolve().parents[2]
    callers = set()
    for path in (source / "teatree").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = (node.func for node in ast.walk(tree) if isinstance(node, ast.Call))
        if any(isinstance(name, ast.Name | ast.Attribute) and _named(name) == "declared_row" for name in names):
            callers.add(path.relative_to(source).as_posix())

    assert callers == _DIRECT_READERS


def _named(node: ast.Name | ast.Attribute) -> str:
    return node.id if isinstance(node, ast.Name) else node.attr


class TestTheStoreIsReadAtMostEveryWindow:
    def _answers(self, monkeypatch: pytest.MonkeyPatch, *answers: SettingRead) -> list[str]:
        asked: list[str] = []
        queue = list(answers)

        def read(key: str, *, db_url: str | None = None) -> SettingRead:
            assert db_url is None
            asked.append(key)
            return queue.pop(0)

        monkeypatch.setattr(repos_row._STATE, "pinned", None)
        monkeypatch.setattr(repos_row._STATE, "cached", None)
        monkeypatch.setattr(cold_reader, "read_setting_confirmed", read)
        return asked

    def test_a_readable_answer_serves_the_next_call(self, monkeypatch: pytest.MonkeyPatch) -> None:
        asked = self._answers(monkeypatch, SettingRead(ROW, readable=True))

        assert repos_row.read_row().value == ROW
        assert repos_row.read_row().value == ROW
        assert asked == [REPOS_SETTING]

    def test_a_failed_read_is_asked_again_on_the_next_call(self, monkeypatch: pytest.MonkeyPatch) -> None:
        asked = self._answers(monkeypatch, SettingRead(None, readable=False), SettingRead(ROW, readable=True))

        assert not repos_row.read_row().readable
        assert repos_row.read_row().value == ROW
        assert asked == [REPOS_SETTING, REPOS_SETTING]
