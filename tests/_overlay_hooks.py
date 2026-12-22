import inspect
from types import SimpleNamespace
from typing import Unpack, cast, get_args, get_origin

from teatree.backends.types import Service
from teatree.core.overlay import OverlayBase, OverlayConfig
from teatree.core.overlays.connectors import ConnectorHooks


def nameable_kwargs(func: object) -> set[str] | None:
    """The keyword names *func* binds by name; ``None`` when a bare ``**kwargs`` accepts any."""
    parameters = inspect.signature(func).parameters.values()
    named = {
        p.name
        for p in parameters
        if p.kind in {inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY}
    }
    catch_all = next((p for p in parameters if p.kind is inspect.Parameter.VAR_KEYWORD), None)
    if catch_all is None:
        return named
    if get_origin(catch_all.annotation) is Unpack and (unpacked := get_args(catch_all.annotation)):
        return named | set(unpacked[0].__annotations__)
    return None


def bind_hooks(overlay: object, hooks: object) -> None:
    for name in dir(hooks):
        if not name.startswith("_"):
            setattr(overlay, name, getattr(hooks, name))


def hooked[T](overlay: T, *hooks: object) -> T:
    if isinstance(overlay, SimpleNamespace):
        stub = StubOverlay()
        for name, value in vars(overlay).items():
            setattr(stub, name, value)
        overlay = cast("T", stub)
    for facet in hooks:
        bind_hooks(overlay, facet)
    return overlay


class StubOverlay(OverlayBase):
    """A real overlay with every hook at its core default, for a test double that overrides one or two hooks."""

    def get_repos(self) -> list[str]:
        return []

    def get_provision_steps(self, worktree: object) -> list:
        return []


class ServiceOverlay(StubOverlay):
    """A stub overlay that declares *services*, so the MCP server registers their tool groups."""

    def __init__(self, *services: Service, connectors: ConnectorHooks | None = None) -> None:
        super().__init__()
        self.config = OverlayConfig(required_third_party_services=frozenset(services))
        bind_hooks(self, connectors or ConnectorHooks())


def stub_overlay(**hooks: object) -> StubOverlay:
    overlay = StubOverlay()
    for name, hook in hooks.items():
        setattr(overlay, name, hook)
    return overlay


_POSITIONAL = frozenset({inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD})
_KEYWORDABLE = frozenset({inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY})
_VARIADIC = frozenset({inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD})


def _missing_params(base: inspect.Signature, override: inspect.Signature) -> list[str]:
    o_params = list(override.parameters.values())
    o_positional_slots = sum(1 for p in o_params if p.kind in _POSITIONAL)
    o_has_var_positional = any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in o_params)
    o_has_var_keyword = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in o_params)
    o_keyword_names = {p.name for p in o_params if p.kind in _KEYWORDABLE}

    missing: list[str] = []
    position = 0
    for param in base.parameters.values():
        if param.kind in _VARIADIC:
            continue
        if param.kind in _POSITIONAL:
            positional_ok = position < o_positional_slots or o_has_var_positional
            keyword_ok = param.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD and (
                param.name in o_keyword_names or o_has_var_keyword
            )
            if not (positional_ok or keyword_ok):
                missing.append(param.name)
            position += 1
        elif not (param.name in o_keyword_names or o_has_var_keyword):
            missing.append(param.name)
    return missing


def _call_signature(cls: type, name: str) -> inspect.Signature:
    signature = inspect.signature(getattr(cls, name))
    if inspect.isfunction(inspect.getattr_static(cls, name)):
        return signature.replace(parameters=list(signature.parameters.values())[1:])
    return signature


def overlay_signature_violations(overlay_cls: type[OverlayBase]) -> list[str]:
    """One message per hook the overlay overrides with a signature that cannot receive what the base forwards."""
    violations: list[str] = []
    for hook in dir(OverlayBase):
        base_attr = getattr(OverlayBase, hook)
        override = getattr(overlay_cls, hook, None)
        if hook.startswith("_") or not callable(base_attr) or override is None or override is base_attr:
            continue
        if missing := _missing_params(_call_signature(OverlayBase, hook), _call_signature(overlay_cls, hook)):
            violations.append(f"{overlay_cls.__name__}.{hook}() cannot accept {', '.join(missing)}")
    return violations
