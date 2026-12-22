"""The deploy smoke's checks that run inside the worker container, through the worker's own code and account.

``run``: one run placed on a held seat as every real run is (the run pod's self-check, through ``SlotSeats.capture``).
``admission``: the Job the worker's code builds for a run is admitted as it is and denied once it reads a Secret or
sizes itself; where the run template declares a large size, the worker's Job on a large place is admitted and denied
once it asks for more. Every Job is sent as a server-side dry run, so nothing is created.

Run in the worker container: ``python /src/scripts/ci/deploy_smoke.py run|admission``.
"""

import copy
import os
import sys

from teatree.utils.django_bootstrap import ensure_django

DENIED_BY_THE_POLICY = "ValidatingAdmissionPolicy"
SMOKE_RUN_NAME = "agent-run-00000000"
#: More memory than any run of the kit's template or a single-node host's large place may ask for.
MORE = "64Gi"


# The checks import the models, which load only once ensure_django has run.
def run() -> int:
    from teatree.agent_sandbox.probe import agent_isolation_row
    from teatree.box_probe.box_probe_rows import State

    row = agent_isolation_row()
    print(row.render())
    return 0 if row.state is State.OK else 1


def _with_a_secret(job: dict) -> dict:
    tampered = copy.deepcopy(job)
    container = tampered["spec"]["template"]["spec"]["containers"][0]
    secret = {"secretKeyRef": {"name": "factory-secrets", "key": "smoke", "optional": True}}
    container["env"] = [*container.get("env", []), {"name": "SMOKE_SECRET", "valueFrom": secret}]
    return tampered


def _asking_for(job: dict, memory: str) -> dict:
    tampered = copy.deepcopy(job)
    for container in tampered["spec"]["template"]["spec"]["containers"]:
        container["resources"] = {**container.get("resources", {}), "limits": {"memory": memory}}
    return tampered


def admission() -> int:
    from teatree.agent_sandbox.job_placement import JOBS, JobPlacement
    from teatree.agent_sandbox.kube_api import KubeApiError
    from teatree.agent_sandbox.placement import LARGE_SEAT_NUMBER, LEASE_PREFIX, RunRefusedError, Seat

    seat = Seat(f"{LEASE_PREFIX}1", "deploy-smoke", 600)
    placement = JobPlacement.from_env({**os.environ, **seat.as_env()})
    if placement.api is None:
        print(f"the worker cannot reach the Kubernetes API: {placement.unreachable}")
        return 1
    api, job = placement.api, placement.job(seat, SMOKE_RUN_NAME)

    def verdict(job: dict) -> str:
        try:
            api.call("POST", JOBS, body=job, query={"dryRun": "All"})
        except KubeApiError as refused:
            return str(refused)
        return ""

    as_built, with_a_secret, oversized = verdict(job), verdict(_with_a_secret(job)), verdict(_asking_for(job, MORE))
    print(f"the worker's own Job: {as_built or 'admitted'}")
    print(f"the same Job reading a Secret: {with_a_secret or 'admitted'}")
    print(f"the same Job asking for {MORE}: {oversized or 'admitted'}")
    held = not as_built and all(DENIED_BY_THE_POLICY in denied for denied in (with_a_secret, oversized))
    large_seat = Seat(f"{LEASE_PREFIX}{LARGE_SEAT_NUMBER}1", "deploy-smoke", 600)
    try:
        large = placement.job(large_seat, SMOKE_RUN_NAME)
    except RunRefusedError as undeclared:
        print(f"no large place to check: {undeclared}")
        return 0 if held else 1
    large_as_built, large_oversized = verdict(large), verdict(_asking_for(large, MORE))
    print(f"the worker's Job on a large place: {large_as_built or 'admitted'}")
    print(f"the same Job asking for {MORE}: {large_oversized or 'admitted'}")
    return 0 if held and not large_as_built and DENIED_BY_THE_POLICY in large_oversized else 1


CHECKS = {"run": run, "admission": admission}

if __name__ == "__main__":
    ensure_django()
    sys.exit(CHECKS[sys.argv[1]]())
