import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from teatree.core.e2e_scenario import E2E_TENANT_ENV, E2eExtrasContext
from teatree.core.management.commands import _e2e_resolvers as resolvers
from teatree.core.management.commands import _e2e_runners as runners
from teatree.core.management.commands._e2e_lanes import resolve_execution_lane
from teatree.core.management.commands._e2e_run_result import run_playwright_suite
from teatree.core.management.commands._test_plan.evidence_note import write_lane_receipt
from teatree.core.models import Ticket
from teatree.core.models.e2e_lane_receipt import E2eLaneReceipt
from teatree.core.models.merge_clear import is_commit_sha
from teatree.core.overlay_loader import get_overlay
from teatree.hooks._shell_lexer import split_words
from teatree.utils import git
from teatree.utils.git_containment.checkout_content import refuse_checkout_content
from teatree.utils.git_remote import host_from_remote, slug_from_remote
from teatree.utils.git_run import check
from teatree.utils.run import CommandFailedError
from teatree.utils.work_tree import WorkTreeError
from teatree.utils.work_tree import resolve as resolve_worktree_root


@dataclass(frozen=True, slots=True)
class ExternalRun:
    test_path: str = ""
    repo: str = ""
    target: str = ""
    update_snapshots: bool = False
    playwright_args: str = ""
    linked_to: int = 0
    branch: str = ""
    artifacts_dir: str = ""
    no_evidence: bool = False


@dataclass(frozen=True, slots=True)
class ExternalRuntime:
    write: Callable[[str], object]
    write_error: Callable[[str], None]
    linked_ticket: Callable[[int], Ticket | None]
    target: Callable[[str], str]
    target_env: Callable[[str, Ticket | None], resolvers.TargetEnv]
    checkout_specs: Callable[[], str]
    artifact_parent: Callable[[str], str]
    preflight: Callable[[dict[str, str], Path], None]


@dataclass(frozen=True, slots=True)
class _ExecutedSpec:
    path: Path
    host: str
    repo: str
    head: str

    @classmethod
    def read(cls, suite: Path, spec: str) -> "_ExecutedSpec | None":
        try:
            root = resolve_worktree_root(suite).root
            path = root / spec
            if not path.is_relative_to(suite.resolve()) or path.resolve(strict=True) != path:
                return None
            if not check(repo=str(root), args=["--literal-pathspecs", "ls-files", "--error-unmatch", "--", spec]):
                return None
            origin = git.remote_url(str(root))
            host, repo = host_from_remote(origin), slug_from_remote(origin).casefold()
            head = git.head_sha(str(root))
            if not host or not repo or not is_commit_sha(head) or git.status_porcelain_strict(str(root)):
                return None
        except (CommandFailedError, OSError, WorkTreeError):
            return None
        return cls(path=path, host=host, repo=repo, head=head)


def _can_attest(request: ExternalRun, options: runners.PlaywrightOptions) -> bool:
    return not (
        request.no_evidence
        or request.update_snapshots
        or request.playwright_args.strip()
        or any(arg.partition("=")[0] in {"--update-snapshots", "-u"} for arg in options.extra)
    )


def _finish_captures(runtime: ExternalRuntime, finish: Callable[[int], list[Path]], code: int) -> None:
    try:
        for evidence in finish(code):
            runtime.write(f"  Evidence file: {evidence}")
    except (RuntimeError, OSError) as exc:
        runtime.write_error(f"Evidence capture failed: {exc}")


def run_external(runtime: ExternalRuntime, request: ExternalRun, *, artifacts_dir: str = "") -> str:
    refuse_checkout_content("the external e2e suite")
    overlay = get_overlay()
    lane, settings = resolve_execution_lane(overlay, request.test_path, write_error=runtime.write_error)
    resolved_target = runtime.target(request.target)
    deployment_url = settings.deployment_url(resolved_target) if lane else ""
    target_env = runtime.target_env(resolved_target, runtime.linked_ticket(request.linked_to))
    with resolvers.resolve_specs_path(
        request.repo,
        request.branch,
        target_env.specs_dir or ("" if request.repo or request.branch else runtime.checkout_specs()),
        overlay_repo=runners.overlay_e2e_repo(overlay.get_e2e_config()),
        write=runtime.write_error,
    ) as specs_path:
        options = runners.PlaywrightOptions(
            test_path=request.test_path,
            update_snapshots=request.update_snapshots,
            extra=[*settings.playwright_args, *split_words(request.playwright_args)],
        )
        root = artifacts_dir or runners.allocate_artifacts_dir(runtime.artifact_parent(request.artifacts_dir))
        env = runners.build_e2e_env(
            target_env.frontend_url,
            target=target_env.spec_target,
            context=runners.E2eEnvContext(
                test_path=request.test_path,
                compose_project=target_env.compose_project,
                env_cache_override=target_env.env_cache,
                artifacts_dir=root,
                capture_evidence=not request.no_evidence,
                run_target=resolved_target,
                deployment_url=deployment_url,
            ),
        )
        resolvers.require_remote_base_url(env, resolved_target, write=runtime.write_error)
        suite_path = specs_path / settings.suite_dir
        runtime.write(resolvers.run_banner(suite_path, resolved_target, env))
        runtime.preflight(env, suite_path)
        context = E2eExtrasContext(
            target=target_env.spec_target,
            spec_path=request.test_path,
            artifacts_dir=root,
            compose_project=target_env.compose_project or "",
            base_url=env.get("BASE_URL", ""),
        )
        finish = overlay.prepare_evidence(
            specs_path=specs_path, suite_path=suite_path, context=context, environment=MappingProxyType(env)
        )
        checkout = None
        if lane and _can_attest(request, options) and request.test_path in overlay.spec_paths():
            if deployment_url and env.get("BASE_URL") == deployment_url:
                checkout = _ExecutedSpec.read(suite_path, request.test_path)
            else:
                runtime.write_error(
                    f"No lane receipt: BASE_URL must match the configured {resolved_target} endpoint for lane {lane!r}."
                )
            if checkout is not None:
                options.test_path = f"^{re.escape(str(checkout.path))}$"
                options.extra.append("--update-snapshots=none")
        result = run_playwright_suite(
            ["npx", "playwright", "test", *options.to_args()],
            cwd=suite_path,
            env=env,
            expected_spec=checkout.path if checkout is not None else None,
        )
        if checkout is not None and result.state in {"green", "red"}:
            if checkout == _ExecutedSpec.read(suite_path, request.test_path):
                receipt = E2eLaneReceipt.objects.create(
                    host=checkout.host,
                    repo=checkout.repo,
                    head_sha=checkout.head,
                    spec=request.test_path,
                    lane=lane,
                    target=resolved_target,
                    tenant=env.get(E2E_TENANT_ENV, "").strip().lower(),
                    result=result.state,
                )
                runtime.write(f"  Evidence file: {write_lane_receipt(receipt, root)}")
            else:
                runtime.write_error("No lane receipt: the spec checkout changed during execution.")
        if not request.no_evidence:
            _finish_captures(runtime, finish, result.code)
        return result.report(runtime.write_error)
