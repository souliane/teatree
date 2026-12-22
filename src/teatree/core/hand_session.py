from teatree.core import session_identity
from teatree.utils.agent_spawn_marker import is_dispatched_agent_process


def automated_actor() -> str:
    """What runs this process in place of a person, or ``""`` when a person's session does."""
    runner = session_identity.runner_principal()
    if runner is not None and session_identity.is_loop_runner_session(runner[0]):
        return "the factory loop"
    return "a dispatched agent" if is_dispatched_agent_process() else ""
