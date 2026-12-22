"""Whether a new forge issue was asked for by a person, and whether the factory may open one nobody asked for.

A creation is a person's request only inside :func:`asked_by_a_person`; any other is the factory's own, which opens
only where ``FACTORY_AUTOMATIC_ISSUES`` is ``on``: one plain setting, the same in both modes, off unless switched on.
Who asked comes from the factory's records: the asker the worker recorded for a task, the run bridge's grant, a
signed-in caller, the operator the start approval already recognises at a terminal, or the owner's own launch of a
command inside a deployed role (:mod:`teatree.core.operator_auth.owner_launch`).
"""

import os
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar

from teatree.core.intake.interactive_operator import interactive_operator
from teatree.core.models import Task
from teatree.core.models.asker import asker_is_admin
from teatree.core.models.errors import StartNotApprovedError
from teatree.core.operator_auth.owner_launch import owner_of_this_launch
from teatree.deploy_roles import ROLE_SETTING
from teatree.deployment_mode import ON

AUTOMATIC_ISSUES_SETTING = "FACTORY_AUTOMATIC_ISSUES"
#: The forge write kinds that open a new item.
CREATING_KINDS = frozenset({"issue_create"})

_asked_by: ContextVar[str] = ContextVar("teatree_issue_asked_by", default="")


@contextmanager
def asked_by_a_person(request: str) -> Iterator[None]:
    """Mark the creations inside as what the person behind *request* asked for; an empty *request* marks none."""
    token = _asked_by.set(request.strip())
    try:
        yield
    finally:
        _asked_by.reset(token)


def task_request(task: Task) -> str:
    """The request a run's task carries: its recorded asker's when that asker is an admin, else nobody's."""
    return f"task:{task.pk}" if asker_is_admin(task.slack_answer_context()) else ""


def caller_request() -> str:
    """A command asks only outside every deployed role, for the operator the start approval recognises; else nobody."""
    if os.environ.get(ROLE_SETTING):
        return ""
    try:
        return interactive_operator()
    except StartNotApprovedError:
        return ""


def command_request() -> str:
    """A command asks for the operator at a terminal outside every deployed role, inside one for the owner's launch."""
    return owner_of_this_launch() if os.environ.get(ROLE_SETTING) else caller_request()


def asked_by_the_caller() -> AbstractContextManager[None]:
    return asked_by_a_person(command_request())


def may_open_an_issue() -> bool:
    """Whether a creation here opens: always for a person's request, else only where the setting is ``on``."""
    return bool(_asked_by.get()) or os.environ.get(AUTOMATIC_ISSUES_SETTING, "").strip() == ON


def unasked_refusal(kind: str) -> str:
    if kind not in CREATING_KINDS or may_open_an_issue():
        return ""
    return (
        f"{kind} is refused: nobody asked for this item and {AUTOMATIC_ISSUES_SETTING} is off here; an admin asks for "
        "it in a message to the factory or runs the command from an admin login outside any agent run"
    )
