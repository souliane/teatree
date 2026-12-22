from collections.abc import Callable, Mapping
from os.path import normpath
from pathlib import Path
from typing import TYPE_CHECKING

from teatree.core.e2e_scenario import EMPTY_EXTRAS_CONTEXT, E2eExtrasContext, Scenario, ServedFrontend
from teatree.core.modelkit.e2e_lane import UNASSIGNED_LANE, E2eLane, SpecLeg, counting_targets
from teatree.core.modelkit.gate_verdict import EvidenceUnavailableError, read_or_refuse

if TYPE_CHECKING:
    from teatree.core.models import Ticket, Worktree


class E2eHooks:
    """End-to-end test hooks every overlay answers."""

    @staticmethod
    def env_extras(env_cache: dict[str, str], *, context: E2eExtrasContext = EMPTY_EXTRAS_CONTEXT) -> dict[str, str]:
        """Overlay-specific Playwright env vars (e.g. ``E2E_TENANT``); ``{}`` default."""
        _ = env_cache, context
        return {}

    @staticmethod
    def run_provenance(spec_path: str) -> str:
        """Manifest entry id (e.g. CI lane) for *spec_path*, recorded on the run; ``""`` default."""
        _ = spec_path
        return ""

    def e2e_lanes(self) -> Mapping[str, E2eLane]:
        """Lane settings by run provenance. Overlays without a manifest use one unnamed lane, on the suite's targets."""
        if self.spec_paths():
            return {}
        targets = counting_targets()
        return {"": E2eLane(targets=targets, counting=targets)}

    @staticmethod
    def e2e_specs_to_run(changed_files: list[str]) -> tuple[str, ...]:
        _ = changed_files
        return ()

    def changed_e2e_specs(self, changed: list[str], *, deleted: frozenset[str]) -> tuple[str, ...]:
        def select() -> tuple[str, ...]:
            registered = set(self.spec_paths()).intersection(changed)
            return tuple(sorted(registered.union(self.e2e_specs_to_run(changed)).difference(deleted)))

        return read_or_refuse("the changed E2E specs", select)

    def validate_project_selection(self, root: Path, selection: str, *, explicit: bool) -> str:
        def validate() -> str:
            path, separator, node = selection.partition("::")
            worktree = Path(normpath(root.absolute()))
            checkout = worktree.resolve()
            selected = Path(normpath(worktree / path))
            if selected.is_relative_to(worktree):
                selected = checkout / selected.relative_to(worktree)
            resolved = selected.resolve()
            specs = self.spec_paths()
            if specs and not resolved.is_relative_to(checkout):
                msg = f"E2E selection {selection!r} is outside the project checkout."
                raise EvidenceUnavailableError(msg)
            matched = []
            for spec in specs:
                path_in_checkout = checkout / spec
                # Pytest collects the symlink under its entry in the selected directory.
                if (
                    path_in_checkout.is_relative_to(selected)
                    or path_in_checkout.is_relative_to(resolved)
                    or path_in_checkout.resolve().is_relative_to(resolved)
                ):
                    matched.append(spec)
            for spec in matched or ([selection] if explicit else []):
                self._required_lane(spec)
            mounted = selected if selected.is_relative_to(checkout) else resolved
            if Path(path).is_absolute() and mounted.is_relative_to(checkout):
                return f"{mounted.relative_to(checkout)}{separator}{node}"
            return selection

        return read_or_refuse(f"the E2E lanes for {selection!r}", validate)

    def lane_id(self, spec_path: str) -> str:
        """The CI lane, including the reserved matrix bucket for specs without an assignment."""
        return self.run_provenance(spec_path) or (UNASSIGNED_LANE if self.spec_paths() else "")

    def _lane_for_spec(self, spec_path: str, lanes: Mapping[str, E2eLane]) -> tuple[str, E2eLane | None]:
        lane = self.lane_id(spec_path)
        return lane, None if lane == UNASSIGNED_LANE else lanes.get(lane)

    def e2e_spec_legs(self, ticket: "Ticket", specs: tuple[str, ...]) -> tuple[SpecLeg, ...]:
        _ = ticket
        if not specs:
            return ()

        def required() -> tuple[SpecLeg, ...]:
            lanes = self.e2e_lanes()
            legs: list[SpecLeg] = []
            for spec in specs:
                lane, settings = self._lane_for_spec(spec, lanes)
                if settings and (leg := settings.leg_for(spec, lane)):
                    legs.append(leg)
            return tuple(legs)

        return read_or_refuse("the E2E lane requirements", required)

    def _required_lane(self, spec_path: str) -> tuple[str, E2eLane]:
        lane, settings = self._lane_for_spec(spec_path, self.e2e_lanes())
        if settings is None:
            msg = f"No E2E settings for lane {lane!r} of {spec_path!r}."
            raise EvidenceUnavailableError(msg)
        return lane, settings

    def execution_lane(self, spec_path: str) -> tuple[str, E2eLane]:
        """Resolve registered runner settings once; unnamed runners can supply their own hooks."""

        def resolve() -> tuple[str, E2eLane]:
            lane, settings = self._required_lane(spec_path)
            if lane:
                return lane, settings
            return lane, E2eLane(
                targets=settings.targets,
                tenant=settings.tenant,
                playwright_args=tuple(self.playwright_args(spec_path)),
                suite_dir=self.suite_dir(spec_path),
            )

        return read_or_refuse(f"the E2E run lane for {spec_path!r}", resolve)

    def playwright_args(self, spec_path: str) -> list[str]:
        _, settings = self._required_lane(spec_path)
        return list(settings.playwright_args)

    def suite_dir(self, spec_path: str) -> str:
        _, settings = self._required_lane(spec_path)
        return settings.suite_dir

    @staticmethod
    def prepare_evidence(
        *, specs_path: Path, suite_path: Path, context: E2eExtrasContext, environment: Mapping[str, str]
    ) -> Callable[[int], list[Path]]:
        """Prepare this invocation's captures before its child; finish them with the child's actual exit code."""
        _ = specs_path, suite_path, context, environment
        return lambda _code: []

    @staticmethod
    def scenarios(spec_path: str) -> tuple[Scenario, ...]:
        """The authored acceptance scenarios for *spec_path*; ``()`` default."""
        _ = spec_path
        return ()

    @staticmethod
    def spec_paths() -> tuple[str, ...]:
        """Enumerate the overlay's registered spec paths; ``()`` default."""
        return ()

    @staticmethod
    def e2e_preflight(
        *, customer: str | None, base_url: str | None, specs_path: Path | None = None
    ) -> list[Callable[[], None]]:
        _ = customer, base_url, specs_path
        return []

    @staticmethod
    def serve_local_frontend(worktree: "Worktree") -> ServedFrontend | None:
        """The frontend this overlay serves for ``--target local`` with no docker stack; ``None`` defers."""
        _ = worktree
        return None

    @staticmethod
    def checkout_specs_dir(worktree: "Worktree") -> str | None:
        """The Playwright directory of the worktree's own checkout, for any target; ``None`` clones the specs repo."""
        _ = worktree
        return None
