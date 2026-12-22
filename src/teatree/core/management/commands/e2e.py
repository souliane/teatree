"""E2E test commands: trigger CI, run from external repo, run from project."""

from dataclasses import dataclass
from pathlib import Path
from typing import IO, Annotated, cast

import typer
from django_typer.management import command

from teatree.core.e2e_scenario import E2E_TENANT_ENV
from teatree.core.intake.resolve import (
    TicketIdentityCollisionError,
    WorkspaceOwnerCollisionError,
    WorktreeNotFoundError,
    WorktreePathConflictError,
    resolve_worktree,
)
from teatree.core.machine_output import MachineOutputCommand, emit
from teatree.core.management.commands import _e2e_external as _external
from teatree.core.management.commands import _e2e_in_tree as _in_tree
from teatree.core.management.commands import _e2e_lanes as _lanes
from teatree.core.management.commands import _e2e_resolvers as _resolvers
from teatree.core.management.commands import _e2e_run_workitem as _workitem
from teatree.core.management.commands import _e2e_runners as _runners
from teatree.core.management.commands._test_plan import committed_captures as _committed_captures
from teatree.core.management.commands._test_plan import from_seams as _from_seams
from teatree.core.management.commands._test_plan import tracked as _tracked_manifest
from teatree.core.management.commands._test_plan import write as _test_plan_write
from teatree.core.management.commands._test_plan.write import TestPlanValidationError
from teatree.core.management.refusal_exit import RefusalExitTyperCommand
from teatree.core.models import Ticket, Worktree
from teatree.core.overlay_loader import get_overlay

# Shared typer.Option declarations for ``write-test-plan``.
_SKIP_HELP = "User-authorised bypass of the capture preflight (red-box / duplicate gates). Not for routine use."
_SKIP_VALIDATION_OPTION = typer.Option(default=False, help=_SKIP_HELP)
_NO_VIDEO_HELP = "Accept a stills-only manifest (screenshots, no video). Refused by default — capture video:'on'."
_ALLOW_NO_VIDEO_OPTION = typer.Option(default=False, help=_NO_VIDEO_HELP)
_JSON_HELP = "Emit the written plan's {path, envs, action} as JSON on stdout (human summary -> stderr)."
_EMBED_HELP = "Commit the run's captures beside the plan (for a plan issued outside this repo) instead of citing them."
_EMBED_CAPTURES_OPTION = typer.Option(default=False, help=_EMBED_HELP)


@dataclass
class DispatchOptions:
    """Common flags forwarded from ``e2e run`` to the resolved runner.

    Bundles the runner-shared flags so internal dispatch methods stay below
    the project's per-function argument cap without per-call ``noqa``.
    """

    test_path: str = ""
    target: str = ""
    update_snapshots: bool = False
    docker: bool = True
    linked_to: int = 0
    branch: str = ""


# `trigger-ci` RETURNS its refusal — the seam is what stops a CI lane treating an
# un-triggered pipeline as triggered.
class Command(MachineOutputCommand, RefusalExitTyperCommand):
    """Run E2E specs and post their evidence — the overlay-agnostic e2e verbs."""

    @command()
    # ast-grep-ignore: ac-django-no-complexity-suppressions
    def run(  # noqa: PLR0913 — wide signature by design: each parameter is a distinct required input
        self,
        work_item: Annotated[
            str,
            typer.Argument(help="Ticket reference (pk, issue number, or issue URL) — the keystone."),
        ] = "",
        test_path: str = "",
        *,
        at: str = "",
        target: str = "",
        update_snapshots: bool = False,
        docker: bool = True,
        linked_to: int = 0,
        branch: str = _runners.BRANCH_OPTION,
    ) -> str:
        """Run E2E tests — the one command that works for every overlay.

        ``work_item`` (the keystone) is a Ticket reference — a pk, an
        issue number, or an issue URL. When given, ``e2e run <work-item>``
        resolves the work item by its Ticket natural key, applies the default
        environment ladder, auto-provisions at the resolved ref, runs, and
        records ``{sha, result, timestamp}`` to the DB-durable recipe so a
        rerun never re-discovers prerequisites serially. ``--at
        last-green|main`` overrides the ladder. When ``work_item`` is empty
        the legacy cwd-resolved behaviour is unchanged.

        Otherwise dispatches to the ``project`` runner (in-repo
        pytest-playwright) or the ``external`` runner (remote playwright repo)
        based on what the overlay's ``get_e2e_config()`` returns. The overlay
        declares ``"runner": "project"`` or ``"runner": "external"``; when
        absent, ``test_dir`` implies ``project`` and ``project_path`` implies
        ``external`` for compatibility.

        ``--target dev|qa|local`` selects the spec target for either runner; the external
        runner also takes ``stack`` (the overlay's host-published frontend, local-mode specs).
        ``--branch``/``--ref`` overrides the ``external`` runner's specs ref.

        ``--linked-to <ticket-pk>``: when the e2e cache repo is not DB-linked to the
        backend worktree (a frequent shape for out-of-tree test repos), name the backend
        ticket explicitly so frontend discovery, ``COMPOSE_PROJECT_NAME``, and the env
        cache feeding ``e2e.env_extras`` all route at the linked stack. ``0`` means "no
        link" (default).

        Runner-specific flags (``--repo``, ``--playwright-args``) stay on the
        explicit ``external`` subcommand to keep this entry point overlay-agnostic.
        """
        opts = DispatchOptions(
            test_path=test_path,
            target=target,
            update_snapshots=update_snapshots,
            docker=docker,
            linked_to=linked_to,
            branch=branch,
        )
        if work_item:
            opts.target = self._resolve_target(opts.target)
            return _workitem.run_work_item(
                _workitem.WorkItemRunRequest(
                    work_item=work_item,
                    at=at,
                    test_path=opts.test_path,
                    target=opts.target,
                ),
                dispatch=lambda artifacts_dir: self._dispatch_runner(opts, artifacts_dir=artifacts_dir),
                write_err=self.stderr.write,
            )
        return self._dispatch_runner(opts)

    def _dispatch_runner(self, opts: DispatchOptions, *, artifacts_dir: str = "") -> str:
        overlay = get_overlay()
        e2e_config = overlay.get_e2e_config()
        runner = e2e_config.get("runner") or self._infer_runner(e2e_config)
        if runner == "project":
            return self._run_project(opts, artifacts_dir=artifacts_dir)
        if runner == "external":
            return _external.run_external(
                self._external_runtime(),
                _external.ExternalRun(
                    test_path=opts.test_path,
                    target=opts.target,
                    update_snapshots=opts.update_snapshots,
                    linked_to=opts.linked_to,
                    branch=opts.branch,
                ),
                artifacts_dir=artifacts_dir,
            )
        self.stderr.write(
            f"Overlay e2e_config has no runner ({e2e_config}). "
            "Set 'runner' to 'project' or 'external' in get_e2e_config().",
        )
        raise SystemExit(2)

    def _external_runtime(self) -> _external.ExternalRuntime:
        return _external.ExternalRuntime(
            self.stdout.write,
            self.stderr.write,
            self._resolve_linked_ticket,
            self._resolve_target,
            self._resolve_target_env,
            self._checkout_specs_dir,
            self._resolve_artifacts_dir,
            self._run_preflight,
        )

    @staticmethod
    def _infer_runner(e2e_config: dict[str, str]) -> str:
        if "test_dir" in e2e_config or "settings_module" in e2e_config:
            return "project"
        if "project_path" in e2e_config:
            return "external"
        return ""

    @command(name="trigger-ci")
    def trigger_ci(self, branch: str = "") -> dict[str, object]:
        """Trigger E2E tests on a remote CI pipeline."""
        from teatree.core.backend_factory import ci_service_from_overlay

        overlay = get_overlay()
        config = overlay.get_e2e_config()
        if not config:
            self.stderr.write("  trigger-ci refused: no E2E config in the overlay (get_e2e_config).")
            raise SystemExit(1)

        ci = ci_service_from_overlay()
        if ci is None:
            self.stderr.write("  trigger-ci refused: no CI service configured.")
            raise SystemExit(1)

        project = config.get("project_path", overlay.get_ci_project_path())
        ref = branch or config.get("ref", "main")
        variables = {"E2E": "true"}
        return ci.trigger_pipeline(project=project, ref=ref, variables=variables)

    def _run_preflight(self, env: dict[str, str], specs_path: Path) -> None:
        """Run overlay-declared preflight checks. Exit non-zero on first failure."""
        checks = get_overlay().e2e_preflight(
            customer=env.get(E2E_TENANT_ENV) or None, base_url=env.get("BASE_URL") or None, specs_path=specs_path
        )
        for check in checks:
            try:
                check()
            except RuntimeError as exc:
                self.stderr.write(f"E2E preflight failed: {exc}")
                raise SystemExit(1) from exc

    def _require_frontend_port(self, worktree: Worktree, linked_ticket: Ticket | None) -> int:
        return _resolvers.require_frontend_port(worktree, linked_ticket, write=self.stderr.write)

    def _resolve_target_env(
        self,
        resolved_target: str,
        linked_ticket: Ticket | None,
    ) -> _resolvers.TargetEnv:
        return _resolvers.resolve_target_env(
            resolved_target,
            linked_ticket,
            write=self.stderr.write,
            require_port=self._require_frontend_port,
            frontend=_resolvers.FrontendConfig(get_overlay().get_e2e_config(), get_overlay().serve_local_frontend),
        )

    def _checkout_specs_dir(self) -> str:
        try:
            worktree = resolve_worktree(read_only=True)
        except (
            WorktreeNotFoundError,
            TicketIdentityCollisionError,
            WorktreePathConflictError,
            WorkspaceOwnerCollisionError,
        ):
            return ""
        return get_overlay().checkout_specs_dir(worktree) or ""

    def _resolve_linked_ticket(self, linked_to: int) -> Ticket | None:
        return _resolvers.resolve_linked_ticket(linked_to, write=self.stderr.write)

    def _resolve_artifacts_dir(self, explicit: str) -> str:
        return _resolvers.resolve_artifacts_dir(explicit, write=self.stderr.write)

    def _resolve_target(self, target: str) -> str:
        return _resolvers.resolve_target(target, write=self.stderr.write)

    @command()
    # ast-grep-ignore: ac-django-no-complexity-suppressions
    def external(  # noqa: PLR0913 — wide signature by design: each parameter is a distinct required input
        self,
        test_path: str = "",
        *,
        repo: str = "",
        target: str = "",
        update_snapshots: bool = False,
        playwright_args: str = "",
        linked_to: int = 0,
        branch: str = _runners.BRANCH_OPTION,
        artifacts_dir: str = "",
        no_evidence: bool = False,
    ) -> str:
        """Run Playwright tests from an external specs repo (the overlay's own, or --repo).

        Two sources for the Playwright working directory (first match wins):

        - ``--repo <name>``: clone the named entry from the DB-home ``e2e_repos`` config and use its ``e2e_dir``.
        - else the overlay's ``get_e2e_config`` repo (its ``url`` cloned at ``ref``), when declared.

        ``--branch``/``--ref`` overrides the specs ref (the ``--repo`` default or the
        overlay ``ref``) to run from an open MR's branch.

        ``--target dev|qa|local|stack`` is deterministic: remote targets keep the
        pre-set ``BASE_URL`` and never scan local ports; ``local`` always discovers the
        local frontend even if a stray ``BASE_URL`` is exported. ``stack`` uses the
        overlay-declared host-published frontend port without resolving a worktree, but
        exports ``local`` as the spec data/credential mode. Empty infers ``dev`` if
        ``BASE_URL`` is set, else ``local``.

        The resolved spec mode is exported as ``T3_E2E_TARGET`` (``stack`` is
        normalized to ``local``) so a dual-mode spec branches on that value rather than
        re-deriving the target from a ``BASE_URL`` host regex.

        Discovers the frontend port from docker-compose (or local process)
        and reads the tenant variant from the env cache.

        ``--linked-to <ticket-pk>``: when the e2e cache repo's auto-registered worktree
        is not DB-linked to the backend stack (``auto:<branch>`` ticket, different
        ticket, or no worktree row at all), name the backend ticket explicitly.
        Discovery, ``COMPOSE_PROJECT_NAME``, and the env cache feeding
        ``e2e.env_extras`` all route at the linked stack. ``0`` means "no link"
        (default).

        Extra Playwright flags (--config, --timeout, --grep, etc.) can be
        passed via --playwright-args: ``--playwright-args="--config x.ts --timeout 120000"``.
        Named lanes take their args from ``e2e_lanes()``. Unnamed lanes use
        ``e2e.playwright_args(test_path)``. Explicit ``--playwright-args`` follow
        the overlay's args. Overrides and snapshot updates cannot issue a lane receipt.
        ``--update-snapshots`` runs ``--update-snapshots=changed``, which needs Playwright 1.50 or later.

        The runner exports the out-of-repo ``T3_E2E_ARTIFACTS_DIR``
        (``--artifacts-dir`` overrides; refused when it resolves inside a repo)
        and the ``T3_E2E_CAPTURE_EVIDENCE`` flag (``--no-evidence`` opts out).
        """
        return _external.run_external(
            self._external_runtime(),
            _external.ExternalRun(
                test_path=test_path,
                repo=repo,
                target=target,
                update_snapshots=update_snapshots,
                playwright_args=playwright_args,
                linked_to=linked_to,
                branch=branch,
                artifacts_dir=artifacts_dir,
                no_evidence=no_evidence,
            ),
        )

    @command()
    def project(
        self,
        test_path: str = "",
        *,
        target: str = "",
        docker: bool = True,
        update_snapshots: bool = False,
    ) -> str:
        """Run E2E tests from the project's own test directory.

        ``--target dev|qa|local`` is exported as ``T3_E2E_TARGET`` for the in-repo
        suite (same contract as the ``external`` runner); empty falls back to
        ``BASE_URL``-based inference. The runner also exports the out-of-repo
        ``T3_E2E_ARTIFACTS_DIR`` and the ``T3_E2E_CAPTURE_EVIDENCE`` flag on every
        managed run; the ``external`` runner carries the
        ``--artifacts-dir`` / ``--no-evidence`` overrides.

        Pass ``--update-snapshots`` to regenerate ``pytest-playwright-visual``
        baselines. Always do this inside the Docker image (the default) — the
        CI runner's Chromium renders fonts at different heights than a developer
        machine's, so locally-generated baselines mismatch in CI.
        """
        return self._run_project(
            DispatchOptions(
                test_path=test_path,
                target=target,
                docker=docker,
                update_snapshots=update_snapshots,
            )
        )

    def _run_project(self, request: DispatchOptions, *, artifacts_dir: str = "") -> str:
        resolved_target = self._resolve_target(request.target)
        if resolved_target == "stack":
            self.stderr.write("--target stack is only supported by the external runner.")
            raise SystemExit(2)
        options = _runners.ProjectRunOptions(
            test_path=request.test_path,
            resolved_target=resolved_target,
            docker=request.docker,
            update_snapshots=request.update_snapshots,
            artifacts_dir=artifacts_dir or _runners.allocate_artifacts_dir(self._resolve_artifacts_dir("")),
            capture_evidence=True,
        )
        return _runners.run_project_suite(options, write_err=self.stderr.write)

    @command(name="in-tree")
    def in_tree(self, test_path: str = "", *, config: str = "") -> str:
        """Run a Playwright config that lives in THIS checkout's e2e dir — no stack, no credentials.

        The third source beside ``project`` (the repo's own pytest suite) and
        ``external`` (a cloned specs repo run against a live stack). What
        distinguishes it is the absence of every precondition those two carry:
        no specs clone, no frontend port, no env cache, no tenant, no
        credentials. The run is exactly ``npx playwright test -c <config>
        [<filter>]`` in the suite directory under ``<checkout>/<e2e_dir>``, with the ambient environment
        untouched — so a browserless CI lane (a static-analysis or unit lane)
        reproduces locally byte-for-byte, in the CONTRIBUTOR's own worktree.

        The checkout is the one the command was invoked from, so a lane runs
        against the branch under review rather than a cached clone of the
        default ref.

        ``--test-path`` is the Playwright filter — a spec, a line-scoped spec
        (``x.spec.ts:42``) or a directory; omitted, the whole config runs.
        Repo-relative (``e2e/suite/tests/x.spec.ts``), e2e-dir-relative
        (``suite/tests/x.spec.ts``) and absolute forms all work.

        Config comes from ``e2e_lanes()`` for named lanes or ``playwright_args()``
        for unnamed lanes. ``--config`` overrides the config or runs it in full
        when the spec is omitted. The command refuses if no config resolves.
        """
        return _in_tree.run_in_tree(test_path, config, write=self.stdout.write, write_error=self.stderr.write)

    @command(name="write-test-plan")
    # ast-grep-ignore: ac-django-no-complexity-suppressions
    def write_test_plan(  # noqa: PLR0913 — django-typer command: every param is a distinct user-facing CLI flag; the arg list IS the public `e2e write-test-plan` surface
        self,
        *,
        manifest: str = "",
        ticket: str = "",
        body_file: str = "",
        artifacts_dir: str = "",
        skip_validation: bool = _SKIP_VALIDATION_OPTION,
        allow_no_video: bool = _ALLOW_NO_VIDEO_OPTION,
        embed_captures: bool = _EMBED_CAPTURES_OPTION,
        json_output: Annotated[bool, typer.Option("--json", help=_JSON_HELP)] = False,
    ) -> _test_plan_write.PlanWriteResult:
        """Write (or update) the ticket's plan at ``test-plans/<repo>-<ticket>.md`` in the e2e repo.

        ONE file per ticket, in the repo that owns the specs it describes — the plan is reviewed and merged
        with them, never posted to the forge. A re-run merges the env(s) it supplies over what the file already
        records. ``--manifest`` is the JSON path/string and the plan's only content source (ticket, title, MRs,
        template, per-env commits + run instant, gap, captures); ``--ticket`` selects the issue;
        ``--skip-validation`` bypasses the capture preflight; ``--allow-no-video`` permits a stills-only manifest
        (refused by default); ``--body-file`` writes a pre-authored body verbatim once every capture it links
        under ``evidence/<plan>/`` resolves and passes the same gates (mutually exclusive with ``--manifest``);
        ``--embed-captures`` commits the captures beside the plan for a plan issued outside this repo — a body's
        linked captures are found under ``--artifacts-dir``; ``--artifacts-dir`` is the root a cited capture's path
        is relative to (default ``T3_E2E_ARTIFACTS_DIR``). Captures already committed beside the plan are
        re-validated on every write, so a hand-placed screenshot cannot skip the preflight. See
        :mod:`._test_plan.write`.
        """
        flags = _test_plan_write.TestPlanFlags(
            ticket=ticket,
            manifest=manifest,
            body_file=body_file,
            artifacts_dir=artifacts_dir,
            skip_validation=skip_validation,
            allow_no_video=allow_no_video,
            embed_captures=embed_captures,
        )
        result = _test_plan_write.run_write_test_plan(flags, write_err=self.stderr.write)
        self._emit_plan_write(result, json_output=json_output)
        return result

    @command(name="verify-plan-captures")
    def verify_plan_captures(
        self,
        *,
        plans_dir: str = "",
        skip_validation: bool = _SKIP_VALIDATION_OPTION,
    ) -> list[str]:
        """Verify every capture committed under ``test-plans/evidence/`` passes the preflight.

        The standing gate over evidence already in git — wire it into a repo's
        pre-commit config or CI so a capture placed beside a plan by hand meets
        the same red-box and duplicate bar ``write-test-plan`` enforces.
        ``--plans-dir`` defaults to ``test-plans`` under the directory ``t3`` was
        invoked from, and refuses loudly when that directory does not exist.
        Exits non-zero naming every offending evidence directory, and refuses
        outright when there is nothing to look at — an absent or image-less
        ``evidence`` tree included.
        """
        self.print_result = False
        try:
            root = Path(plans_dir) if plans_dir else _committed_captures.resolve_default_plans_dir()
            failures = _committed_captures.verify_plans_dir(root, skip=skip_validation)
        except TestPlanValidationError as err:
            self.stderr.write(str(err))
            raise SystemExit(1) from err
        for failure in failures:
            self.stderr.write(failure)
        if failures:
            raise SystemExit(1)
        self.stderr.write(f"  Committed captures under {root} all carry a highlight box and are distinct.")
        return failures

    @command(name="write-plan-from-seams")
    def write_plan_from_seams(
        self,
        *,
        ticket: str = "",
        spec_path: str = "",
        artifacts_dir: str = "",
        title: str = "",
        json_output: Annotated[bool, typer.Option("--json", help=_JSON_HELP)] = False,
    ) -> _test_plan_write.PlanWriteResult:
        """Assemble the ``scenario-plan`` file from the overlay seams instead of a manifest.

        Folds ``overlay.scenarios``, the run's captures, and the recipe's
        recorded SHAs. ``--spec-path`` / ``--artifacts-dir`` default to the
        recipe's recorded ``last_run``.
        """
        request = _from_seams.FromSeamsRequest(
            ticket=ticket, spec_path=spec_path, artifacts_dir=artifacts_dir, title=title
        )
        result = _from_seams.run_from_seams(request, write_err=self.stderr.write)
        self._emit_plan_write(result, json_output=json_output, source="from-seams")
        return result

    def _emit_plan_write(
        self, result: _test_plan_write.PlanWriteResult, *, json_output: bool, source: str = ""
    ) -> None:
        """Route a plan write through the machine-output seam: payload to stdout, summary to stderr."""
        self.print_result = False
        emit(
            result,
            json_output=json_output,
            out=cast("IO[str]", self.stdout),
            err=cast("IO[str]", self.stderr),
            human=_test_plan_write.summary_line(result, source=source),
        )

    @command(name="tracked-manifest")
    def tracked_manifest(self, *, manifest: str = "") -> str:
        """Print a manifest's authored half (run provenance stripped) for a private test repo to commit."""
        return _tracked_manifest.run_tracked_manifest(
            manifest=manifest, write_out=self.stdout.write, write_err=self.stderr.write
        )

    @command()
    def lanes(
        self,
        *,
        json_output: Annotated[
            bool, typer.Option("--json", help="Emit the {lane: [spec]} split as a JSON CI matrix.")
        ] = False,
        names: bool = False,
        lane: str = "",
    ) -> dict[str, list[str]]:
        """Emit the ``{lane: [spec, ...]}`` split derived from the overlay's registered specs.

        Core folds ``overlay.spec_paths()`` by ``run_provenance`` so a CI
        matrix derives from the manifest the overlay already registered.
        ``--json`` prints the object (a CI matrix); ``--names`` prints every spec
        one per line (a shell loop); ``--lane <n>`` filters to one lane.
        """
        self.print_result = False
        return _lanes.run_lanes(
            _lanes.LaneOptions(as_json=json_output, names=names, lane=lane),
            overlay=get_overlay(),
            out=cast("IO[str]", self.stdout),
            err=cast("IO[str]", self.stderr),
        )
