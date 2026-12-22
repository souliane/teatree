from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from django.shortcuts import redirect, render
from django.views.decorators.http import require_GET, require_POST

from teatree.core.modelkit.phases import SUBAGENT_BY_PHASE
from teatree.core.skill_sources import skill_demands_by_overlay
from teatree.dash import audit
from teatree.dash.skill_control import (
    SkillDashboard,
    SkillDashboardSource,
    build_skill_dashboard,
    filter_skill_dashboard,
    load_cached_receipt,
)
from teatree.dash.skills import recent_skill_assurance
from teatree.dash.views.base import actor, nav_context
from teatree.path_helpers import get_data_dir
from teatree.provisioning.declared import (
    DeclaredDependency,
    project_root_for_running_code,
    skills_declared_in_apm_manifest,
)
from teatree.provisioning.skills_cli import SkillsCliError, SkillsInventoryReceiptError, refresh_inventory_receipt
from teatree.skill_support.agent_declarations import default_agents_dir
from teatree.skill_support.demands import SkillDemand
from teatree.skill_support.index import DEFAULT_SKILLS_DIR
from teatree.skill_support.inventory import SkillInventory

if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse


SKILL_STATUS_OPTIONS = (
    ("", "All"),
    ("collision", "Collision"),
    ("required", "Required"),
    ("update", "Update available"),
)


@dataclass(frozen=True, slots=True)
class DashboardState:
    dashboard: SkillDashboard
    inventory: SkillInventory
    apm_dependencies: tuple[DeclaredDependency, ...]
    runtime_demands: tuple[SkillDemand, ...]


@dataclass(frozen=True, slots=True)
class _RenderOptions:
    operation_error: str = ""
    status: int = 200
    nav_collision_count: int | None = None
    query: str = ""
    selected_status: str = ""


def _receipt_path() -> Path:
    return get_data_dir("skills") / "inventory.json"


def _load_state() -> DashboardState:
    inventory = SkillInventory.load(
        namespace="t3",
        skills_dir=DEFAULT_SKILLS_DIR,
        agents_dir=default_agents_dir(),
        phase_agents={
            phase: agent.removeprefix("t3:")
            for (_role, phase), agent in SUBAGENT_BY_PHASE.items()
            if agent.startswith("t3:")
        },
    )
    root = project_root_for_running_code()
    dependencies = tuple(skills_declared_in_apm_manifest(root / "apm.yml")) if root is not None else ()
    demands = tuple(demand for overlay_demands in skill_demands_by_overlay().values() for demand in overlay_demands)
    cached = load_cached_receipt(_receipt_path())
    dashboard = build_skill_dashboard(
        source=SkillDashboardSource(inventory, dependencies, demands),
        receipt=cached.receipt,
        receipt_error=cached.error,
        now=datetime.now(UTC),
    )
    return DashboardState(dashboard, inventory, dependencies, demands)


def _render(
    request: "HttpRequest",
    state: DashboardState,
    options: _RenderOptions | None = None,
) -> "HttpResponse":
    render_options = options or _RenderOptions()
    collision_count = (
        state.dashboard.collision_count
        if render_options.nav_collision_count is None
        else render_options.nav_collision_count
    )
    context = {
        **nav_context("dash:skills", skills_collision_count=collision_count),
        "inventory": state.dashboard,
        "operation_error": render_options.operation_error,
        "skill_query": render_options.query,
        "skill_status": render_options.selected_status,
        "status_options": SKILL_STATUS_OPTIONS,
        "recent_assurance": recent_skill_assurance(),
    }
    return render(request, "dash/skills.html", context, status=render_options.status)


@require_GET
def skills(request: "HttpRequest") -> "HttpResponse":
    state = _load_state()
    query = request.GET.get("q", "")
    selected_status = request.GET.get("status", "")
    filtered = filter_skill_dashboard(state.dashboard, query=query, status=selected_status)
    return _render(
        request,
        replace(state, dashboard=filtered),
        _RenderOptions(
            nav_collision_count=state.dashboard.collision_count,
            query=query,
            selected_status=selected_status,
        ),
    )


@require_POST
def skills_refresh(request: "HttpRequest") -> "HttpResponse":
    try:
        refresh_inventory_receipt(_receipt_path())
    except (OSError, SkillsCliError, SkillsInventoryReceiptError) as error:
        audit.record(actor=actor(request), action="skills:refresh-failed")
        return _render(request, _load_state(), _RenderOptions(operation_error=str(error), status=502))
    audit.record(actor=actor(request), action="skills:refresh")
    return redirect("dash:skills")
