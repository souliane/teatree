"""E2E seam value types: the authoring ``Scenario`` + the runner→seam context.

An overlay declares its per-feature acceptance scenarios as instances of the
frozen :class:`Scenario` dataclass and returns them from
:meth:`~teatree.core.overlays.e2e.E2eHooks.scenarios`. Core owns the single
authoring shape here — one definition every overlay ships instances of, rather
than each overlay redeclaring the same field names beside its own ``Capture``
type and hand-mapping into the render dict.

:class:`E2eExtrasContext` is the frozen run context the runner hands
:meth:`~teatree.core.overlays.e2e.E2eHooks.env_extras` so an overlay's extras key
off the *same* target core routed at. Both concerns live in this leaf
module so ``teatree.core.overlay`` (the seam) and the runner both import them
without a cycle.

These are pure value objects: no ORM, no code host, no CLI. The
authoring→render mapping (into the ``scenario-plan`` wire ``TypedDict``) lives
with the assembler in
:mod:`teatree.core.management.commands._test_plan.from_seams`.
"""

from dataclasses import dataclass, field

#: The variables an e2e run reads its tenant and app from.
E2E_TENANT_ENV = "E2E_TENANT"
E2E_APP_ENV = "E2E_APP"

_UI_MODALITY = "ui"
_API_MODALITY = "api"


@dataclass(frozen=True, slots=True)
class E2eExtrasContext:
    """The resolved run context the runner hands :meth:`E2eHooks.env_extras`.

    Every field is something core resolved for this run: ``target`` (the spec mode
    ``"dev"`` / ``"qa"`` / ``"local"``; a stack execution is normalized to
    ``"local"`` before this seam), ``spec_path`` (the
    selected Playwright spec), ``artifacts_dir`` (the out-of-repo capture root the
    runner exported as ``T3_E2E_ARTIFACTS_DIR``), ``compose_project`` (the
    teatree-managed docker-compose project), and ``base_url`` (the resolved
    ``BASE_URL`` the runner is about to export to the child process). An overlay
    reads these instead of re-deriving them, so its extras can never disagree
    with core's routing — ``os.environ`` still holds the *host* process's env,
    not the dict the runner builds for the subprocess, so an overlay reading
    ``os.environ.get("BASE_URL")`` can see a stale or empty value even though the
    child will get the right one. A frozen context — not a widening parameter
    list — so a future field is an additive change, not another signature break.
    """

    target: str = ""
    spec_path: str = ""
    artifacts_dir: str = ""
    compose_project: str = ""
    base_url: str = ""


EMPTY_EXTRAS_CONTEXT = E2eExtrasContext()


@dataclass(frozen=True, slots=True)
class ServedFrontend:
    """A frontend an overlay serves for ``--target local`` where no stack runs.

    ``url`` is where it listens. ``spec_target`` is the spec mode its backend needs: a build served on
    localhost against a deployed backend runs its specs in that environment's mode and logins, never the
    local stack's. ``specs_dir`` is the Playwright directory of the checkout under test, used instead of
    cloning the overlay's specs repository; empty keeps the clone.
    """

    url: str
    spec_target: str = "local"
    specs_dir: str = ""


@dataclass(frozen=True, slots=True)
class Capture:
    """One evidence capture a scenario declares: a named ``slot`` and its caption.

    ``slot`` is the capture's stable identity — the assembler resolves it to a
    file under the run's artifacts dir (``<slot>`` or ``<slot>.png``), so a
    scenario names the captures it expects and core fails loud when a declared
    slot has no file. ``caption`` is the human line rendered above the image.
    """

    slot: str
    caption: str = ""


@dataclass(frozen=True, slots=True)
class Scenario:
    """One acceptance scenario an overlay authors for a spec.

    ``modality`` is ``"ui"`` (captioned screenshots) or ``"api"`` (a contract
    check with no screenshot). A ``"ui"`` scenario declares the captures it
    expects in ``captures``; an ``"api"`` scenario declares none. The render
    side (``scenario-plan`` template) receives the resolved image markdown for
    each capture — this authoring shape carries only the intent.
    """

    surface: str
    title: str = ""
    preconditions: str = ""
    steps: tuple[str, ...] = ()
    expected: str = ""
    modality: str = _UI_MODALITY
    captures: tuple[Capture, ...] = field(default_factory=tuple)

    @property
    def is_api(self) -> bool:
        """True when the scenario is an API-contract check (no screenshot)."""
        return self.modality == _API_MODALITY
