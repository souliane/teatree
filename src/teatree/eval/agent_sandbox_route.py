"""Where an eval's model child starts: through the overlay's agent sandbox when one is registered, else here."""

from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from teatree.eval.models import EvalSpec


class EvalSandbox(Protocol):
    def runs_evals_here(self) -> bool: ...
    def eval_credential(self, credential: str | None) -> str | None: ...
    def eval_scratch(self) -> Path | None: ...
    def refuse_eval_scenario(self, features: tuple[str, ...]) -> None: ...
    def eval_options[O](self, options: O) -> O: ...
    def eval_seat(self, run_seconds: float) -> AbstractContextManager[None]: ...


def agent_sandbox() -> EvalSandbox | None:
    from teatree.core.overlay_loader import get_all_overlays

    for overlay in get_all_overlays().values():
        if (sandbox := overlay.agent_sandbox) is not None:
            return sandbox
    return None


def runs_evals_here() -> bool:
    return (sandbox := agent_sandbox()) is not None and sandbox.runs_evals_here()


def pinned_credential(credential: str | None) -> str | None:
    return credential if (sandbox := agent_sandbox()) is None else sandbox.eval_credential(credential)


def scratch_dir() -> str | None:
    if (sandbox := agent_sandbox()) is None or (scratch := sandbox.eval_scratch()) is None:
        return None
    return str(scratch)


def refuse_unsupported(spec: "EvalSpec") -> None:
    from teatree.eval.toolset import scenario_exposes_subagent_spawn

    if (sandbox := agent_sandbox()) is None:
        return
    uses = {
        "fixture": bool(spec.fixture),
        "cli_stubs": bool(spec.cli_stubs),
        "production_hooks": spec.production_hooks,
        "sub-agent spawn": scenario_exposes_subagent_spawn(spec),
    }
    sandbox.refuse_eval_scenario(tuple(feature for feature, used in uses.items() if used))


def agent_sandbox_options[O](options: O) -> O:
    return options if (sandbox := agent_sandbox()) is None else sandbox.eval_options(options)


def eval_seat(run_seconds: float) -> AbstractContextManager[None]:
    return nullcontext() if (sandbox := agent_sandbox()) is None else sandbox.eval_seat(run_seconds)
