"""The argv the worker builds for a verb it runs on an admin's behalf: targets, a strict option set, its own fields."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pkgutil import resolve_name

from teatree.agent_sandbox.t3_routes import SEPARATOR, Route, arguments_after
from teatree.git_sha import is_full_git_sha

REVIEWED_SHA = "--reviewed-sha"
FORGE = "--forge"
CLEAR = "ticket clear"
AUTHORIZE = "review authorize"


#: The fields the worker adds to a verb's argv from the run's targets, options and task.
type WorkerFields = Callable[[Sequence[str], Mapping[str, str], int], list[str]]


class NotTheRunsToSetError(ValueError):
    pass


def refusal(command: str, reason: str) -> NotTheRunsToSetError:
    return NotTheRunsToSetError(f"t3 {command}: {reason}")


def _no_fields(_targets: Sequence[str], _options: Mapping[str, str], _run_task: int) -> list[str]:
    return []


def _the_admin_the_run_answers(targets: Sequence[str], options: Mapping[str, str], run_task: int) -> list[str]:
    """The admin the coordinating run answers, for a merge request their own words link; read after the registry."""
    approver_fields: WorkerFields = resolve_name("teatree.agent_sandbox.admin_consent.approver_fields")
    return approver_fields(targets, options, run_task)


def _reviewer_of_the_passed_review(targets: Sequence[str], options: Mapping[str, str], _run_task: int) -> list[str]:
    from teatree.approvals.authorizing_verdict import authorizing_verdict_at

    pull_request, slug = targets
    if not pull_request.isdecimal():
        raise refusal(CLEAR, f"{pull_request!r} is not a pull request number")
    if not (sha := options.get(REVIEWED_SHA, "")):
        raise refusal(CLEAR, f"{REVIEWED_SHA} names the commit whose recorded review the worker looks up")
    verdict = authorizing_verdict_at(slug=slug, pr_id=int(pull_request), head_sha=sha)
    if verdict is None:
        missing = f"the merge_safe review verdict of {slug} {pull_request} at {sha} is missing or under a standing hold"
        raise refusal(CLEAR, f"{missing}: a reviewing task records it first")
    return ["--reviewer-identity", verdict.reviewer_identity]


@dataclass(frozen=True, slots=True)
class OnBehalfVerb:
    targets: int
    options: frozenset[str]
    worker_fields: WorkerFields = _no_fields


VERBS: dict[str, OnBehalfVerb] = {
    "review approve": OnBehalfVerb(targets=2, options=frozenset({FORGE})),
    AUTHORIZE: OnBehalfVerb(targets=1, options=frozenset(), worker_fields=_the_admin_the_run_answers),
    CLEAR: OnBehalfVerb(
        targets=2, options=frozenset({REVIEWED_SHA, FORGE}), worker_fields=_reviewer_of_the_passed_review
    ),
    "post delete": OnBehalfVerb(targets=0, options=frozenset({"--channel", "--ts", "--thread-ts"})),
    "post edit": OnBehalfVerb(targets=0, options=frozenset({"--channel", "--ts", "--text", "--thread-ts"})),
    "post unreact": OnBehalfVerb(targets=0, options=frozenset({"--channel", "--ts", "--emoji"})),
}


def worker_argv(argv: Sequence[str], route: Route, *, run_task: int = 0) -> list[str]:
    """*argv* rebuilt from what a run may name; every identity and approval field is the worker's."""
    rest = arguments_after(argv, route)
    head = [word for word in argv[: len(argv) - len(rest)] if word != SEPARATOR]
    command = " ".join(head[-route.depth :])
    if (verb := VERBS.get(command)) is None:
        raise refusal(command, "the worker builds no call of it on an admin's behalf")
    accepted = ", ".join(sorted(verb.options))
    targets: list[str] = []
    options: dict[str, str] = {}
    words = iter(rest)
    for word in words:
        if not word.startswith("-"):
            targets.append(word)
            continue
        name, inline, value = word.partition("=")
        if name not in verb.options:
            reason = (
                f"{name} is not the run's to set, the worker sets the identity and approval fields; it takes {accepted}"
            )
            raise refusal(command, reason)
        if not (value := value if inline else next(words, "")) or value.startswith("-"):
            raise refusal(command, f"{name} needs a value")
        options[name] = value
    if len(targets) != verb.targets:
        raise refusal(command, f"it takes {verb.targets} targets and {accepted}, and {len(targets)} were named")
    if REVIEWED_SHA in options and not is_full_git_sha(options[REVIEWED_SHA]):
        raise refusal(command, f"{REVIEWED_SHA} is the full 40-character commit id of the reviewed tree")
    named = [word for name in sorted(options) for word in (name, options[name])]
    return [*head, *targets, *named, *verb.worker_fields(targets, options, run_task)]


def rebuilds(argv: Sequence[str], route: Route) -> bool:
    rest = arguments_after(argv, route)
    head = [word for word in argv[: len(argv) - len(rest)] if word != SEPARATOR]
    return " ".join(head[-route.depth :]) in VERBS
