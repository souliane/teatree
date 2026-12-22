"""Every check CI runs keeps running in the same kinds of run, whichever job or script now holds it.

A job's text is its own shell plus every repository script that shell calls, so a step moved out of the workflow into
``scripts/ci/`` or ``dev/`` is still found. Which jobs a kind of run creates is read from their conditions.
"""

import re

import pytest

from tests._ci_workflows import (
    DAILY,
    DOCS_PULL_REQUEST,
    MAIN,
    PULL_REQUEST,
    REPO_ROOT,
    WEEKLY,
    created_jobs,
    job_text,
    jobs,
    load_workflow,
    steps,
    uses,
    workflow_paths,
)

EVERY_PULL_REQUEST = (PULL_REQUEST, DOCS_PULL_REQUEST)
KEPT = [
    *(
        (kind, pattern)
        for kind in (PULL_REQUEST, DOCS_PULL_REQUEST, MAIN)
        for pattern in (
            r"prek run --all-files --config \.pre-commit-config\.yaml",
            r"gitleaks\.py dir --config \.gitleaks\.toml --redact --no-banner --exit-code 1 \.",
            r"manage\.py makemigrations --check --dry-run",
            r"scripts/ci/audit_canary\.py",
            r"pip-audit@[\d.]+ --strict --vulnerability-service osv",
            r"uv audit --frozen --no-default-groups",
            r"scripts/hooks/generate_sbom\.sh",
            r"refuse-tracked-ignored-files\.sh",
            r"python -m scripts\.ci\.regenerate_docs --check",
            r"scripts/ci/render-manifests\.sh",
            r"kubeconform -strict -summary -kubernetes-version [\d.]+",
        )
    ),
    *(
        (kind, pattern)
        for kind in (PULL_REQUEST, MAIN, WEEKLY)
        for pattern in (
            r"core_shards\.py complete",
            r"coverage report --skip-covered",
            r"t3 ci coverage",
        )
    ),
    *(
        (kind, pattern)
        for kind in EVERY_PULL_REQUEST
        for pattern in (
            r"prek run gate-relaxation",
            r"prek run no-silent-skip",
            r"prek run skill-prose-ban",
            r"git reset --soft",
            r"scripts/ci/loc_ratchet\.py",
            r"check_module_health\.py --from-ref",
            r"check_doc_update\.py",
            r"check_e2e_no_skip\.py",
        )
    ),
    (DOCS_PULL_REQUEST, r"docs_reading_tests\.py tests\b"),
    (DAILY, r"pip-audit@[\d.]+ --strict"),
    (DAILY, r"uv audit --frozen"),
    (DAILY, r"scripts/ci/audit_canary\.py"),
    (WEEKLY, r"durations_refresh\.py"),
    (WEEKLY, r"dev/test-shuffle\.sh"),
    (WEEKLY, r"t3 mutation run --all"),
]


def _created_text(kind: str) -> dict[str, str]:
    workflow = load_workflow()
    return {name: job_text(jobs(workflow)[name]) for name in created_jobs(workflow, kind)}


@pytest.mark.parametrize(("kind", "pattern"), KEPT)
def test_the_check_still_runs_in_its_kind_of_run(kind: str, pattern: str) -> None:
    created = _created_text(kind)
    holders = [name for name, text in created.items() if re.search(pattern, text)]

    assert holders, f"no job of a {kind} run runs {pattern!r}; jobs created: {sorted(created)}"


_RUNS_PREK = re.compile(r"\buv run prek run\b")


def _runs_prek(step: dict) -> bool:
    return bool(_RUNS_PREK.search(job_text({"steps": [step]})))


def _prek_steps() -> list[tuple[str, dict, dict]]:
    return [(name, job, step) for name, job in jobs(load_workflow()).items() for step in steps(job) if _runs_prek(step)]


def _skipped(job: dict, step: dict) -> set[str]:
    declared = {**job.get("env", {}), **step.get("env", {})}.get("SKIP", "")
    return {hook.strip() for hook in str(declared).split(",") if hook.strip()}


@pytest.mark.parametrize("kind", [PULL_REQUEST, DOCS_PULL_REQUEST, MAIN])
def test_tach_and_the_import_contracts_run_in_every_run_that_lints(kind: str) -> None:
    created = created_jobs(load_workflow(), kind)
    whole_tree = [
        (job, step)
        for name, job, step in _prek_steps()
        if name in created and "prek run --all-files" in str(step.get("run", ""))
    ]

    assert whole_tree
    assert all(not {"tach", "import-linter"} & _skipped(job, step) for job, step in whole_tree)


def test_the_whole_tree_hook_run_skips_only_the_staged_secret_scan_that_has_its_own_job() -> None:
    skipped = [_skipped(job, step) for _, job, step in _prek_steps() if "--all-files" in str(step.get("run", ""))]

    assert skipped == [{"gitleaks"}]


def _prek_jobs() -> dict[str, dict]:
    return {name: job for name, job, _ in _prek_steps()}


def test_every_job_that_runs_prek_keeps_the_hook_store_in_the_workspace_keyed_by_the_hook_config() -> None:
    key = "prek-${{ hashFiles('.pre-commit-config.yaml') }}"
    for name, job in _prek_jobs().items():
        cache_steps = [step for step in steps(job) if step.get("uses", "").startswith("actions/cache/")]

        assert job["env"]["PREK_HOME"] == "${{ github.workspace }}/.prek-cache", name
        assert cache_steps, name
        assert all(step["with"] == {"path": ".prek-cache", "key": key} for step in cache_steps), name


def test_one_job_saves_the_hook_store_even_after_a_red_hook_and_the_others_only_read_it() -> None:
    saving = {
        name: step
        for name, job in _prek_jobs().items()
        for step in steps(job)
        if step.get("uses", "").startswith("actions/cache/save@")
    }

    assert list(saving) == ["lint"]
    assert saving["lint"]["if"].startswith("${{ !cancelled()")
    assert not any(
        step.get("uses", "").startswith("actions/cache@") for job in _prek_jobs().values() for step in steps(job)
    )


def test_a_cold_hook_store_is_filled_by_the_retrying_fetch_before_any_hook_runs() -> None:
    for name, job in _prek_jobs().items():
        runs = [str(step.get("run", "")) for step in steps(job)]
        fetch = next(index for index, run in enumerate(runs) if "scripts/ci/prek-fetch-hooks.sh" in run)
        first_hook = next(index for index, step in enumerate(steps(job)) if _runs_prek(step))

        assert steps(job)[fetch]["if"] == "steps.prek-store.outputs.cache-hit != 'true'", name
        assert fetch < first_hook, name


def test_no_hook_lane_may_fail_without_blocking() -> None:
    assert [
        name for name, job, step in _prek_steps() if "continue-on-error" in job or "continue-on-error" in step
    ] == []


def test_the_staged_gates_run_after_the_diff_is_staged_and_refuse_an_empty_one() -> None:
    gates = job_text(jobs(load_workflow())["pr-gates"])
    staged = gates.index('git reset --soft "$merge_base"')

    assert staged < gates.index("if git diff --cached --quiet; then") < gates.index("prek run gate-relaxation")
    assert gates.index("check_module_health.py") < staged, "a ref-comparing gate after the reset compares nothing"


def test_every_action_a_workflow_uses_is_pinned_to_a_full_commit() -> None:
    unpinned = [
        f"{path}: {action}"
        for path in workflow_paths()
        for action in uses(load_workflow(path))
        if not action.startswith("./") and not re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", action)
    ]

    assert unpinned == []


def test_no_workflow_reaches_for_a_secret_or_a_model_account() -> None:
    texts = {path: (REPO_ROOT / path).read_text(encoding="utf-8") for path in workflow_paths()}

    assert [str(path) for path, text in texts.items() if "secrets." in text] == []
    assert [str(path) for path, text in texts.items() if "@anthropic-ai/claude-code" in text] == []
