"""Compose runs the admin on a laptop for development; nothing that deploys an instance names it as a way to."""

import re

import yaml

from teatree.deploy_layout import KUBERNETES_DIR, LOCAL_DEVELOPMENT_COMPOSE
from teatree.deploy_roles import ROLE_SETTING, Role
from tests._ci_workflows import REPO_ROOT, tracked_files

DEPLOY_PAGE = "docs/deploy.md"
LOCAL_ONLY = "local development only"
NAMES_COMPOSE = re.compile(r"compose", re.IGNORECASE)


def _text(path: str) -> str:
    return (REPO_ROOT / path).read_text(encoding="utf-8")


def test_the_compose_file_says_first_that_it_is_for_local_development_only() -> None:
    assert LOCAL_ONLY in _text(LOCAL_DEVELOPMENT_COMPOSE).splitlines()[0]


def test_no_compose_service_runs_a_role_but_the_admin() -> None:
    services = yaml.safe_load(_text(LOCAL_DEVELOPMENT_COMPOSE))["services"]

    roles = {(service.get("environment") or {}).get(ROLE_SETTING) for service in services.values()} - {None}

    assert roles == {Role.ADMIN}
    assert [name for name, service in services.items() if Role.WORKER in str(service.get("command", ""))] == []


def test_the_deploy_page_names_compose_only_as_local_development() -> None:
    lines = [line for line in _text(DEPLOY_PAGE).splitlines() if NAMES_COMPOSE.search(line)]

    assert lines, "the control: the page says where compose belongs"
    assert [line for line in lines if LOCAL_ONLY not in line] == []


def test_nothing_in_the_kubernetes_kit_names_compose() -> None:
    kit = [path for path in tracked_files() if path.startswith(f"{KUBERNETES_DIR}/")]

    assert kit, "the control: the kit is tracked"
    assert [path for path in kit if NAMES_COMPOSE.search(_text(path))] == []
