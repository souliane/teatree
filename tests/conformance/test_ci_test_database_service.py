"""Every CI job that runs the suites starts the one PostgreSQL test service, at the major of the kit's server."""

import re

from teatree.deploy_layout import BASE_DOCKERFILE, DATABASE_IMAGE, DATABASE_MAJOR, LOCAL_DEVELOPMENT_COMPOSE
from tests._ci_workflows import CI_WORKFLOW, REPO_ROOT, job_text, jobs, load_workflow, workflow_paths
from tests.pg_engine.databases import TEST_DB_URL_ENV

SERVICE = "postgres"
COMPOSE = REPO_ROOT / LOCAL_DEVELOPMENT_COMPOSE
TEST_IMAGE = REPO_ROOT / "dev" / "Dockerfile.test"
RUNTIME_BASE_IMAGE = REPO_ROOT / BASE_DOCKERFILE
_CLIENT_PACKAGE = re.compile(r"\bpostgresql-client(?:-(\d+))?\b")
CLIENT_SCRIPT = "scripts/ci/install-postgres-client.sh"
_RUNS_THE_SUITES = re.compile(r"(?:^|[\s;&|(])(?:pytest|t3 mutation run)\s")
_IN_A_CONTAINER = re.compile(r"\bdocker run\b")
_MAJOR = re.compile(r"\bpostgres:(\d+)\b")
_IMAGE_MAJOR = re.compile(r"\bimage:[^\n]*?\bpostgres:(\d+)\b")
#: The jobs the predicate must find, so a predicate that stops matching cannot pass on an empty set.
KNOWN_SUITE_JOBS = frozenset(
    {
        "dash-e2e",
        "pytest-core",
        "jscpd-scan",
        "docs-readers",
        "test-shuffle",
        "mutation-diff",
        "mutation-full",
    }
)


def _commands(job: dict) -> str:
    return "\n".join(line for line in job_text(job).splitlines() if not line.lstrip().startswith("#"))


def _suite_jobs() -> dict[str, dict]:
    """The jobs on a hosted machine; the private copy's own checks use the server of the runner they name."""
    return {
        f"{path.name}:{name}": job
        for path in workflow_paths()
        for name, job in jobs(load_workflow(path)).items()
        if _RUNS_THE_SUITES.search(_commands(job))
    }


def _service(job: dict) -> dict:
    return job.get("services", {}).get(SERVICE, {})


def _ci_service() -> dict:
    return _service(jobs(load_workflow())["pytest-core"])


def _service_major() -> str:
    (major,) = _MAJOR.findall(_ci_service()["image"])
    return major


def test_the_predicate_finds_every_known_suite_job() -> None:
    assert {name.removeprefix(f"{CI_WORKFLOW.name}:") for name in _suite_jobs()} >= KNOWN_SUITE_JOBS


def test_every_job_that_runs_the_suites_starts_the_one_test_database() -> None:
    missing = sorted(name for name, job in _suite_jobs().items() if _service(job) != _ci_service())

    assert missing == []


def test_the_service_is_spelled_once_and_waits_for_its_health_check() -> None:
    text = (REPO_ROOT / CI_WORKFLOW).read_text(encoding="utf-8")

    assert len(_IMAGE_MAJOR.findall(text)) == 1
    assert "pg_isready" in _ci_service()["options"]


def test_the_workflow_points_the_suites_at_the_published_port() -> None:
    url = load_workflow()["env"][TEST_DB_URL_ENV]
    (published,) = {port.split(":")[0] for port in _ci_service()["ports"]}

    assert url.startswith(f"postgresql://{SERVICE}@localhost:{published}/")


def test_a_suite_run_in_a_container_reaches_the_service_through_the_host_network() -> None:
    contained = {name: _commands(job) for name, job in _suite_jobs().items() if _IN_A_CONTAINER.search(_commands(job))}

    assert contained
    assert all("--network host" in text and f"-e {TEST_DB_URL_ENV}" in text for text in contained.values())


def test_local_development_the_test_image_and_the_runtime_image_client_use_the_service_major() -> None:
    major = _service_major()

    assert _IMAGE_MAJOR.findall(COMPOSE.read_text(encoding="utf-8")) == [major]
    assert f"postgresql-client-{major}" in TEST_IMAGE.read_text(encoding="utf-8")
    assert _CLIENT_PACKAGE.findall(RUNTIME_BASE_IMAGE.read_text(encoding="utf-8")) == [str(DATABASE_MAJOR)]


def test_the_kit_s_server_and_the_test_service_run_one_major() -> None:
    assert _service_major() == str(DATABASE_MAJOR)
    assert DATABASE_IMAGE.startswith(f"postgres:{DATABASE_MAJOR}-")


def test_every_job_that_runs_the_suites_on_the_runner_sets_up_the_client_of_that_major() -> None:
    on_the_runner = {
        name: _commands(job) for name, job in _suite_jobs().items() if not _IN_A_CONTAINER.search(_commands(job))
    }

    assert on_the_runner
    assert sorted(name for name, text in on_the_runner.items() if CLIENT_SCRIPT not in text) == []
    assert "DATABASE_MAJOR" in (REPO_ROOT / CLIENT_SCRIPT).read_text(encoding="utf-8")
