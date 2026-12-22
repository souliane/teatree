import json
from datetime import datetime
from pathlib import Path

import pytest
from pytest_django.plugin import DjangoDbBlocker

from teatree.agent_sandbox.t3_routes import Via, classify
from teatree.forge_writer.fingerprint import fingerprint
from tests._forge_read_kit import (
    ARTIFACT,
    FIXTURES,
    JOB_LOG,
    PROJECT,
    SNIPPET,
    STORAGE,
    TOKEN,
    copy_test_core,
    reading_worker,
)
from tests._real_core_kit import RealCore

pytestmark = pytest.mark.django_db(transaction=True)

PATH = "projects/example%2Fother/pipelines/4101/jobs"


@pytest.fixture(scope="session")
def forge_core(
    tmp_path_factory: pytest.TempPathFactory, worker_template_built: str, django_db_blocker: DjangoDbBlocker
) -> RealCore:
    with django_db_blocker.unblock():
        return copy_test_core(tmp_path_factory.mktemp("forge-core"))


class TestForgeRead:
    @pytest.mark.parametrize("bridged", [False, True], ids=["worker", "slot"])
    def test_a_run_reads_no_project_that_is_not_declared(
        self, tmp_path: Path, forge_core: RealCore, *, bridged: bool
    ) -> None:
        with reading_worker(tmp_path, forge_core, bridged=bridged) as reader:
            result = reader.run("projects/example%2Funlisted/pipelines/4101/jobs", "--why", "look around")

            assert result.returncode != 0
            assert "declared repositories only" in result.stderr
            assert reader.lines("requests") == []

    @pytest.mark.parametrize("bridged", [False, True], ids=["worker", "slot"])
    def test_pipeline_reads_record_each_request(self, tmp_path: Path, forge_core: RealCore, *, bridged: bool) -> None:
        with reading_worker(tmp_path, forge_core, bridged=bridged) as reader:
            for pipeline in (4101, 4102):
                result = reader.run(
                    f"projects/example%2Fother/pipelines/{pipeline}/jobs?per_page=100",
                    "--why",
                    "check the two pipeline answers",
                )
                assert result.returncode == 0, result.stderr
                assert json.loads(result.stdout) == json.loads(
                    (FIXTURES / f"pipeline_{pipeline}_jobs.json").read_text()
                )
            grants = reader.rows("ops_forgewrite")
            assert len(grants) == 2
            assert all(
                row["method"] == "GRANT"
                and row["kind"] == "capability_grant"
                and row["project_path"] == PROJECT
                and row["run_id"] == "727"
                and row["fingerprint"] == fingerprint(TOKEN)
                for row in grants
            )
            logs = reader.lines("logs")
            reads = [line for line in logs if line["event"] == "forge_read"]
            assert len(reads) == 2
            for line, pipeline in zip(reads, (4101, 4102), strict=True):
                assert line["who"] == "727"
                assert line["path"] == f"projects/example%2Fother/pipelines/{pipeline}/jobs?per_page=100"
                assert line["why"] == "check the two pipeline answers"
                assert line["fingerprint"] == fingerprint(TOKEN)
                assert datetime.fromisoformat(line["when"]).utcoffset() is not None
            assert TOKEN not in json.dumps([grants, logs, reader.lines("requests"), result.stdout, result.stderr])
            assert not reader.rows("teatree_deferred_question")

    @pytest.mark.parametrize(
        "path",
        [
            "https://gitlab.com/api/v4/" + PATH,
            "https://elsewhere.example/api/v4/" + PATH,
            "//elsewhere.example/" + PATH,
            "gitlab.com/api/v4/" + PATH,
            "projects/example%2Fother/../jobs",
            "projects/example%2Fother/%2e%2e/jobs",
            "projects/example%2Fother/%252e%252e/jobs",
            "projects/example%2Fother/jobs\nother",
            "projects/example%2Fother/jobs%0aother",
            "projects/example%2Fother/jobs#fragment",
            "projects/example%2Fother/jobs?sudo=example-owner",
            "projects/example%2Fother/jobs?_method=POST",
            "projects/example%2Fother/jobs?search=%23&sudo=example-owner",
            "projects/example%2Fother/jobs?search=%23&private_token=other-token",
            "projects/example%2Fother/jobs?%5Fmethod=POST",
            "projects/example%2Fother/jobs?search=" + "x" * 65536,
            "projects/example%2Fother/jobs?search=x;private_token=other-token",
            "projects/example%2Fother/jobs?search=x;sudo=example-owner",
            "projects/example%2Fother/jobs?job_token=other-token",
            "projects/example%2Fother/jobs?feed%5Ftoken=other-token",
            "projects/example%2Fother/jobs?Private-Token=other-token",
        ],
    )
    def test_an_unusable_path_is_refused_before_reading(self, tmp_path: Path, forge_core: RealCore, path: str) -> None:
        with reading_worker(tmp_path, forge_core) as reader:
            result = reader.run(path, "--why", "check jobs")
            assert result.returncode != 0
            assert "relative project API path" in result.stderr
            assert not reader.lines("requests")
            assert not reader.rows("ops_forgewrite")
            assert len([line for line in reader.lines("logs") if line["event"] == "forge_read"]) == 1

    def test_a_non_get_intent_is_refused_before_reading(self, tmp_path: Path, forge_core: RealCore) -> None:
        with reading_worker(tmp_path, forge_core) as reader:
            result = reader.run(PATH, "--why", "check jobs", "--method", "POST")
            assert result.returncode != 0
            assert "No such option" in result.stderr
            assert "--method" in result.stderr
            assert "Unknown command" not in result.stderr
            assert not reader.lines("requests")

    def test_an_answer_above_the_limit_is_refused(self, tmp_path: Path, forge_core: RealCore) -> None:
        with reading_worker(tmp_path, forge_core, answer="large") as reader:
            result = reader.run(PATH, "--why", "check jobs")
            assert result.returncode != 0
            assert "response exceeds" in result.stderr
            assert not result.stdout
            assert [line["url"] for line in reader.lines("requests")].count(f"https://gitlab.com/api/v4/{PATH}") == 1

    def test_a_read_without_a_credential_names_the_remedy_without_a_question(
        self, tmp_path: Path, forge_core: RealCore
    ) -> None:
        with reading_worker(tmp_path, forge_core, kind="none") as reader:
            result = reader.run(PATH, "--why", "check jobs")
            assert result.returncode != 0
            assert result.stderr.strip().splitlines()[-1].startswith("capability_missing:")
            assert "configure an active operator" in result.stderr
            assert not reader.rows("teatree_deferred_question")
            assert not reader.lines("requests")

    def test_a_known_project_id_reads_with_the_factory_token(self, tmp_path: Path, forge_core: RealCore) -> None:
        with reading_worker(tmp_path, forge_core) as reader:
            result = reader.run("projects/123/pipelines/4101/jobs", "--why", "check jobs by project id")
            assert result.returncode == 0, result.stderr
            assert json.loads(result.stdout) == json.loads((FIXTURES / "pipeline_4101_jobs.json").read_text())
            assert reader.rows("ops_forgewrite")[0]["project_path"] == PROJECT

    def test_a_redirect_is_refused_without_following_it(self, tmp_path: Path, forge_core: RealCore) -> None:
        with reading_worker(tmp_path, forge_core, answer="redirect") as reader:
            result = reader.run(PATH, "--why", "check jobs")
            assert result.returncode != 0
            assert "HTTP 302" in result.stderr
            assert not result.stdout
            assert [line["url"] for line in reader.lines("requests")].count(f"https://gitlab.com/api/v4/{PATH}") == 1

    def test_a_slot_reads_a_full_job_log_as_bytes_with_the_workers_login(
        self, tmp_path: Path, forge_core: RealCore
    ) -> None:
        with reading_worker(tmp_path, forge_core, bridged=True) as reader:
            result = reader.run("projects/example%2Fother/jobs/701/trace", "--why", "read the whole job log", "--raw")
            assert result.returncode == 0, result.stderr
            assert result.stdout.encode() == JOB_LOG
            assert [line["raw"] for line in reader.lines("logs") if line["event"] == "forge_read"] == [True]

    @pytest.mark.parametrize(
        "path",
        [
            "projects/123/members",
            "user",
            PATH,
            "projects/example%2Fother/jobs/2/../../members",
            "projects/example%2Fother/jobs/2/%2e%2e/%2e%2e/members",
            "projects/example%2Fother/jobs/2/trace?private=1",
            "projects/example%2Fother/jobs/2%2Ftrace",
            "projects/example%2Fother/snippets/801",
            "projects/example%2Fother/snippets/801/raw?ref=main",
            "projects/example%2Fother/snippets/801%2Fraw",
            "projects/example%2Fother/snippets/801/files/main/plan.md/raw",
            "projects/example%2Fother/snippets/801/raw/../../members",
            "snippets/801/raw",
        ],
    )
    def test_a_raw_read_of_anything_else_is_refused_before_any_credential_is_read(
        self, tmp_path: Path, forge_core: RealCore, path: str
    ) -> None:
        with reading_worker(tmp_path, forge_core) as reader:
            result = reader.run(path, "--why", "read something else", "--raw")
            assert result.returncode != 0
            assert not result.stdout
            assert not reader.lines("requests")
            assert not reader.rows("ops_forgewrite")

    @pytest.mark.parametrize("bridged", [False, True], ids=["worker", "slot"])
    def test_a_raw_snippet_read_returns_its_content_with_the_workers_login(
        self, tmp_path: Path, forge_core: RealCore, *, bridged: bool
    ) -> None:
        path = "projects/example%2Fother/snippets/801/raw"
        with reading_worker(tmp_path, forge_core, bridged=bridged) as reader:
            result = reader.run(path, "--why", "read the plan snippet", "--raw")
            assert result.returncode == 0, result.stderr
            assert result.stdout.encode() == SNIPPET
            assert reader.lines("requests")[-1] == {
                "method": "GET",
                "url": f"https://gitlab.com/api/v4/{path}",
                "fingerprint": fingerprint(TOKEN),
            }
            assert [line["raw"] for line in reader.lines("logs") if line["event"] == "forge_read"] == [True]

    def test_a_raw_artifact_read_returns_its_bytes(self, tmp_path: Path, forge_core: RealCore) -> None:
        with reading_worker(tmp_path, forge_core) as reader:
            result = reader.run("projects/example%2Fother/jobs/701/artifacts", "--why", "read the build", "--raw")
            assert result.returncode == 0, result.stderr
            assert result.stdout.encode("latin-1") == ARTIFACT

    def test_an_artifact_redirected_off_the_forge_is_fetched_there_without_the_token(
        self, tmp_path: Path, forge_core: RealCore
    ) -> None:
        with reading_worker(tmp_path, forge_core) as reader:
            result = reader.run("projects/example%2Fother/jobs/702/artifacts", "--why", "read the build", "--raw")
            assert result.returncode == 0, result.stderr
            hops = [(line["url"], line["fingerprint"]) for line in reader.lines("requests")]
            assert hops[-2:] == [
                ("https://gitlab.com/api/v4/projects/example%2Fother/jobs/702/artifacts", fingerprint(TOKEN)),
                (STORAGE, fingerprint("")),
            ]

    def test_a_redirect_that_stays_on_the_forge_is_refused_and_not_followed(
        self, tmp_path: Path, forge_core: RealCore
    ) -> None:
        with reading_worker(tmp_path, forge_core) as reader:
            result = reader.run("projects/example%2Fother/jobs/703/artifacts", "--why", "read the build", "--raw")
            assert result.returncode != 0
            assert not result.stdout
            assert "redirect" in result.stderr
            assert "https://gitlab.com/api/v4/projects/123/members" not in [
                line["url"] for line in reader.lines("requests")
            ]

    def test_forge_reads_are_bridged_without_a_ticket_binding(self) -> None:
        route = classify(["teatree", "forge_read", PATH, "--why", "check another project"])
        assert route.via is Via.BRIDGED
        assert route.bound is None

    @pytest.mark.parametrize(
        "option", ["--settings=planted", "--settings", "--pythonpath=.", "--pythonp=.", "--sett=planted"]
    )
    def test_an_option_that_loads_code_is_refused_before_the_command_starts(
        self, tmp_path: Path, forge_core: RealCore, option: str
    ) -> None:
        with reading_worker(tmp_path, forge_core, bridged=True) as reader:
            marker = reader.config.cwd_root / "ticket" / "planted-ran"
            (reader.config.cwd_root / "ticket" / "planted.py").write_text(
                f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran')\n", encoding="utf-8"
            )
            arguments = [PATH, "--why", "check jobs", option]
            if "=" not in option:
                arguments.append("planted")
            result = reader.run(*arguments)
            assert result.returncode != 0
            assert "does not take" in result.stderr
            assert not marker.exists()
            assert not reader.lines("requests")

    def test_a_refused_request_records_its_path_without_query_values_that_could_hold_a_credential(
        self, tmp_path: Path, forge_core: RealCore
    ) -> None:
        with reading_worker(tmp_path, forge_core) as reader:
            result = reader.run(
                "projects/example%2Fother/jobs?private_token=fake-value-0002&page=2;access_token=fake-value-0003&job_token=fake-value-0004",
                "--why",
                "check jobs",
            )
            assert result.returncode != 0
            [line] = [line for line in reader.lines("logs") if line["event"] == "forge_read"]
            assert line["path"] == (
                "projects/example%2Fother/jobs?private_token=redacted&page=2&access_token=redacted&job_token=redacted"
            )
            recorded = json.dumps([reader.lines("logs"), result.stdout, result.stderr])
            assert "fake-value-0002" not in recorded
            assert "fake-value-0003" not in recorded
            assert "fake-value-0004" not in recorded

    def test_an_unexpected_failure_prints_only_its_type_even_with_locals_requested(
        self, tmp_path: Path, forge_core: RealCore
    ) -> None:
        with reading_worker(tmp_path, forge_core, answer="crash") as reader:
            result = reader.run(PATH, "--why", "probe", "--show-locals")
            assert result.returncode != 0
            assert result.stderr.strip().splitlines()[-1] == "forge read failed: RuntimeError"
            assert "Traceback" not in result.stderr
            assert TOKEN not in json.dumps([reader.lines("logs"), result.stdout, result.stderr])

    def test_a_path_too_long_for_a_url_is_refused_with_no_traceback(self, tmp_path: Path, forge_core: RealCore) -> None:
        with reading_worker(tmp_path, forge_core) as reader:
            result = reader.run(
                "projects/example%2Fother/jobs?search=" + "x" * 65536, "--why", "probe", "--show-locals"
            )
            assert result.returncode != 0
            assert "Traceback" not in result.stderr
            assert TOKEN not in result.stderr
            assert not reader.lines("requests")
