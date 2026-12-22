"""The path rules answer yes, no or unsure; only unsure paths are left to a recorded assessment.

Asked through the instance overlay, so the test also proves each overlay answer reads the one set of rules.
"""

import pytest

from teatree.core.evidence.e2e_need import E2eNeed
from teatree.merge_gates.e2e_need_paths import VISUAL_QA_GLOBS
from teatree.seam_default.overlay import DefaultOverlay
from teatree.utils.prek_config import PREK_CONFIG_NAMES
from teatree.visual_qa import detect_targets


@pytest.mark.parametrize(
    ("paths", "need"),
    [
        (["apps/shop/src/app/order.component.scss"], E2eNeed.YES),
        (["apps/shop/src/app/order.component.html"], E2eNeed.YES),
        (["apps/shop/src/app/app.routes.ts"], E2eNeed.YES),
        (["apps/shop/src/assets/i18n/en.json"], E2eNeed.YES),
        (["apps/shop/src/app/order.component.spec.ts"], E2eNeed.NO),
        (["backend/apps/orders/migrations/0002_add.py"], E2eNeed.NO),
        (["docs/architecture.md", "libs/shop/feature/README.md"], E2eNeed.NO),
        (["e2e/playwright/shop/cart.spec.ts", "e2e/pages/cart.page.ts"], E2eNeed.YES),
        (["e2e/fixtures/order.json"], E2eNeed.YES),
        (["e2e/README.md", "e2e/specs/notes.md"], E2eNeed.NO),
        (["apps/shop/src/app/trim.guard.ts"], E2eNeed.UNCERTAIN),
        (["apps/shop/src/app/notification.effects.ts", "apps/shop/src/app/order.component.ts"], E2eNeed.UNCERTAIN),
        (["apps/x/tests/order.component.ts"], E2eNeed.UNCERTAIN),
        (["apps/shop/src/app/trim.guard.ts", "apps/shop/src/app/order.component.scss"], E2eNeed.YES),
        (["backend/apps/orders/serializers.py"], E2eNeed.YES),
        (["public/app.js"], E2eNeed.YES),
        (["tests/products.test.js", "src/Price.test.tsx"], E2eNeed.NO),
        (["some/unanticipated/file.xyz"], E2eNeed.YES),
        ([], E2eNeed.NO),
    ],
)
def test_the_paths_answer_yes_no_or_unsure(paths: list[str], need: E2eNeed) -> None:
    assert DefaultOverlay().classify_e2e_need(paths) is need


@pytest.mark.parametrize(
    "path",
    [
        ".gitlab-ci.yml",
        "backend/.gitlab-ci.yml",
        "ci/core.yml",
        "backend/ci/main.yaml",
        ".github/workflows/ci.yml",
        "scripts/ci/fetch-hooks.sh",
        "backend/scripts/ci/shard_stats.py",
        ".gitignore",
        "backend/.pre-commit-config.yaml",
        "backend/apps/orders/tests/test_views.py",
    ],
)
def test_ci_files_repo_dotfiles_and_tests_do_not_impact_the_display(path: str) -> None:
    assert DefaultOverlay().classify_customer_display_impact([path]) is False


@pytest.mark.parametrize("name", PREK_CONFIG_NAMES)
def test_a_hook_config_prek_reads_does_not_impact_the_display(name: str) -> None:
    assert DefaultOverlay().classify_customer_display_impact([name, f"backend/{name}"]) is False


def test_an_unsure_change_still_counts_as_display_impacting_for_the_two_way_verdict() -> None:
    assert DefaultOverlay().classify_customer_display_impact(["apps/shop/src/app/trim.guard.ts"]) is True


@pytest.mark.parametrize("glob", VISUAL_QA_GLOBS)
def test_every_visual_qa_path_is_display_impacting(glob: str) -> None:
    path = glob.replace("**/", "libs/shared/").replace("**", "logo.svg").replace("*", "cart")
    overlay = DefaultOverlay()

    assert overlay.visual_qa_targets([path]) == ["/"]
    assert overlay.classify_customer_display_impact([path]) is True


def test_a_changed_e2e_spec_names_itself_as_a_spec_that_must_run() -> None:
    changed = [
        "e2e/playwright/shop/cart.spec.ts",
        "e2e/pages/cart.page.ts",
        "apps/shop/src/app/order.component.spec.ts",
        "e2e/README.md",
    ]

    assert DefaultOverlay().e2e_specs_to_run(changed) == ("e2e/playwright/shop/cart.spec.ts",)


def test_a_changed_test_file_of_a_pytest_browser_suite_is_a_spec_too() -> None:
    changed = ["e2e/dash/test_loops.py", "shop/e2e/test_cart.py", "e2e/dash/conftest.py", "tests/shop/test_cart.py"]

    assert DefaultOverlay().e2e_specs_to_run(changed) == ("e2e/dash/test_loops.py", "shop/e2e/test_cart.py")


@pytest.mark.parametrize(
    ("paths", "targets"),
    [
        (["libs/feature/src/lib/cart.service.ts"], ["/"]),
        (["libs/feature/src/lib/+state/order.reducer.ts"], ["/"]),
        (["apps/shop/src/app/order.component.html"], ["/"]),
        (["apps/shop/src/app/order.component.spec.ts"], []),
        (["e2e/playwright/shop/cart.spec.ts", "e2e/pages/cart.page.ts"], []),
        (["backend/apps/orders/serializers.py"], []),
    ],
)
def test_visual_qa_runs_for_frontend_source_not_only_styling(paths: list[str], targets: list[str]) -> None:
    assert detect_targets(paths, DefaultOverlay()) == targets


def test_runtime_frontend_is_shipped_frontend_source_and_not_the_e2e_suite() -> None:
    overlay = DefaultOverlay()

    assert overlay.changes_runtime_frontend(["libs/feature/src/lib/cart.service.ts"]) is True
    for page in ("public/app.js", "src/Price.tsx", "src/Price.vue"):
        assert overlay.changes_runtime_frontend([page]) is True
    assert overlay.changes_runtime_frontend(["tests/products.test.js"]) is False
    assert overlay.changes_runtime_frontend(["e2e/pages/cart.page.ts", "docs/guide.md"]) is False
