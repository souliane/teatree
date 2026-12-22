"""CI builds every environment on a uv-managed Python, whose interpreter starts without LD_LIBRARY_PATH."""

from tests._ci_workflows import jobs, load_workflow, steps, workflow_paths


def test_the_ci_workflow_builds_every_environment_on_a_uv_managed_python() -> None:
    workflow = load_workflow()
    overriding = sorted(
        name
        for name, job in jobs(workflow).items()
        if any("UV_PYTHON_PREFERENCE" in scope.get("env", {}) for scope in (job, *steps(job)))
    )

    assert workflow["env"]["UV_PYTHON_PREFERENCE"] == "only-managed"
    assert overriding == []


def test_every_setup_uv_step_caches_the_managed_python() -> None:
    uncached = sorted(
        f"{path.name}:{name}"
        for path in workflow_paths()
        for name, job in jobs(load_workflow(path)).items()
        for step in steps(job)
        if str(step.get("uses", "")).startswith("astral-sh/setup-uv@")
        and step.get("with", {}).get("cache-python") is not True
    )

    assert uncached == []
