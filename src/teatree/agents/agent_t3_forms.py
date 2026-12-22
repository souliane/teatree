"""The form an agent's ``t3`` command takes so it stays a read and reaches no paid provider."""

from collections.abc import Sequence

#: A flag a command needs to stay a read: its live form probes a provider with the worker's keys.
REQUIRED_FLAG = {"tokens": "--cached"}
#: Flags that make the command probe a provider with a token of the caller's, or pin a routing choice.
BANNED_FLAGS = {"tokens": ("--token", "--pick")}


class ProviderReachingFormError(ValueError):
    pass


def banned_flag_refusal(command: str, args: Sequence[str]) -> str | None:
    """Why *args* may not reach *command*: one is a banned flag, as ``--flag`` or ``--flag=value``."""
    banned = BANNED_FLAGS.get(command, ())
    if any(arg.partition("=")[0] in banned for arg in args):
        return f"t3 {command} may not take a token or pin a choice"
    return None


def agent_form(command: str, args: Sequence[str]) -> list[str]:
    """*command*'s *args* as an agent's run serves them: a banned flag refused, the required flag added."""
    if (refusal := banned_flag_refusal(command, args)) is not None:
        raise ProviderReachingFormError(refusal)
    required = REQUIRED_FLAG.get(command)
    return [*args] if required is None or required in args else [*args, required]
