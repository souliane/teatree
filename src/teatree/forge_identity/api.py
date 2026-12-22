"""Lazy worker entry points keep writer introspection independent of user-secret readers."""

from importlib import import_module

from teatree.forge_identity.types import Action, Identity, Narrowing


def resolve(repo: str, action: Action, *, forge: str = "gitlab", opening: bool = True) -> Identity:
    return import_module("teatree.forge_identity.ladder").choose(repo, action, forge=forge, opening=opening)


def resolve_bot_alone(repo: str, action: Action, *, forge: str = "gitlab") -> Identity:
    return import_module("teatree.forge_identity.ladder").choose(repo, action, only=Narrowing.BOT_ALONE, forge=forge)


def resolve_reads_only(repo: str, action: Action, *, forge: str = "gitlab") -> Identity:
    return import_module("teatree.forge_identity.ladder").choose(repo, action, only=Narrowing.READS_ONLY, forge=forge)


def read_token(repo: str, *, forge: str = "gitlab") -> str:
    return resolve(repo, Action.READ, forge=forge).credential().value()


def explain(repo: str, action: Action) -> str:
    return import_module("teatree.forge_identity.explanation").explanation(repo, action)


def serve_git_login(path: str, verb: str) -> None:
    import_module("teatree.forge_identity.lanes").git_login(path, verb)


def denied(identity: Identity, status: int) -> None:
    import_module("teatree.forge_identity.ladder").denied(identity, status)
