"""Docker-by-default routing decision for the metered eval + benchmark lanes.

The metered ``api`` lane and ``t3 eval benchmark`` default to running IN the CI
container (``dev/Dockerfile.test``): a metered run bills the API, so it must
never accidentally run on the host. The model-free / deterministic / subscription
lanes spawn no agent and stay host-default.

Two predicates break the re-route loop and gate the host escape:

*   :func:`~teatree.utils.eval_container.in_container` (re-exported here) — the
    docker runner set ``T3_EVAL_IN_CONTAINER=1`` on the container, so the
    in-container re-invocation runs the command in-process.
*   :func:`should_route_to_docker` — a metered command runs in-process ONLY when
    it is already in the container OR ``--local`` was passed; otherwise it routes
    back through :func:`~teatree.cli.eval.docker.run_eval_in_docker`.

:func:`warn_local_metered` prints the loud host-run warning for the ``--local``
escape.
"""

import sys

from teatree.eval.agent_sandbox_route import runs_evals_here
from teatree.utils.eval_container import IN_CONTAINER_ENV_VAR, in_container

__all__ = ["IN_CONTAINER_ENV_VAR", "in_container", "should_route_to_docker", "warn_local_metered"]


def should_route_to_docker(*, metered: bool, local: bool) -> bool:
    """Whether a metered/benchmark command must re-route through the CI container.

    Routes to docker only for a *metered* lane that is NOT already in the
    container and was NOT given the explicit ``--local`` host escape. A
    non-metered lane (model-free / deterministic / subscription) is never routed. Under an agent sandbox the run
    stays where it is: the worker has no docker, and the model child goes to an agent slot.
    """
    if not metered:
        return False
    return not (local or in_container() or runs_evals_here())


def warn_local_metered(*, metered: bool) -> None:
    """Print the host-run warning for a ``--local`` metered run (no-op otherwise).

    A ``--local`` metered run is an explicit host escape. Use it for durable
    history gates that must persist/read the runner DB, or for quick host checks;
    Docker remains the reproducible default when no durable ledger is needed.
    """
    if not metered:
        return
    print(  # noqa: T201 — loud, intentional operator warning on stderr.
        "WARNING: --local runs the metered eval on the HOST. Use this only for "
        "durable-history gates that need the runner DB, or for a quick host check; "
        "Docker remains the reproducible default when no durable ledger is needed.",
        file=sys.stderr,
    )
