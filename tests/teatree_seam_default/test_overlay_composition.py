"""Fitness check: an entry-point overlay is one class built from per-concern hook classes.

The class registered on the ``teatree.overlays`` entry point inherits ``OverlayBase`` and,
for the hooks it overrides, hook classes named ``*Hooks``; no ``*Mixin`` base appears in
its MRO, and no hook is reached through a facet object.
"""

import inspect
from importlib.metadata import entry_points

from teatree.core.overlay import OverlayBase, OverlayConfig
from teatree.seam_default.overlay import DefaultOverlay

# Prefixes that name a teatree extension-point hook. A public method whose name
# starts with one of these is presumed to be an override of an OverlayBase /
# OverlayConfig / MetadataHooks hook — unless it is an overlay-private helper
# listed in ``_OVERLAY_ONLY_METHODS`` below.
_HOOK_PREFIXES = (
    "get_",
    "uses_",
    "validate_",
    "build_",
    "classify_",
    "detect_",
    "can_",
    "declared_",
    "resolve_",
    "db_import",
)

# Overlay-private methods that happen to match a hook prefix but are NOT base
# hooks — settings getters, the dockerized-migrate builder, and the app-DB-name
# resolver live only on the default overlay. Every other hook-prefixed method MUST
# resolve to a base hook; if a base hook is renamed upstream, the overlay's
# override silently stops overriding and drops into this "not on any base"
# bucket — which the test then flags (because it is not allow-listed here).
# Keeping this list explicit is the whole safety net: a new entry is a
# deliberate "this is overlay-only" decision.
_OVERLAY_ONLY_METHODS = frozenset(
    {
        "build_dockerized_migrate",
        "get_dev_db_password",
        "get_gitlab_url",
        "get_partner_channels",
        "loop_merge_guard",
        "resolve_app_db_name",
    }
)


def _is_hook_name(name: str) -> bool:
    return not name.startswith("_") and any(name == p or name.startswith(p) for p in _HOOK_PREFIXES)


def _is_statically_defined(obj: object, name: str) -> bool:
    """True only for a method defined on a class in ``obj``'s MRO.

    ``OverlayConfig._register_secret`` injects ``get_<secret>`` readers as
    *instance* attributes at ``__init__`` (a closure taking ``_key=<pass_key>``).
    Those are framework-generated, never static overrides, and their ``_key``
    default is backward-compatible — comparing their signature to the base hook
    is a false positive. Restricting the contract checks to class-defined
    methods skips them while still covering every real override.
    """
    return name not in vars(obj) and any(name in vars(klass) for klass in type(obj).__mro__)


def _param_names(func: object) -> list[str]:
    """Parameter names with a leading ``self`` stripped.

    A bound method (instance access) omits ``self``; an unbound base function
    (class access) includes it. Normalising both lets a bound impl and an
    unbound base hook compare equal when their real parameter lists match.
    """
    params = list(inspect.signature(func).parameters)
    return params[1:] if params and params[0] == "self" else params


def _entry_point_overlay_classes() -> list[type]:
    return [ep.load() for ep in entry_points(group="teatree.overlays")]


def _factory_collaborators() -> dict[str, tuple[type, type]]:
    """The default overlay class, each of its hook classes and its config class, paired with their contract base.

    The overlay and every hook class it inherits are checked against ``OverlayBase``: a hook the default side
    defines must be one core declares, so a renamed core hook turns this red instead of overriding nothing.
    """
    hook_classes = {base.__name__: (base, OverlayBase) for base in DefaultOverlay.__bases__ if base is not OverlayBase}
    return {
        "overlay": (DefaultOverlay, OverlayBase),
        **hook_classes,
        "config": (type(DefaultOverlay().config), OverlayConfig),
    }


def _static_public_methods(owner: type) -> set[str]:
    """Public method names defined on a class in ``owner``'s MRO.

    Reads ``vars(klass)`` rather than ``inspect.getmembers(obj)`` so a Pydantic
    ``OverlayConfig`` instance is never touched via its deprecated ``__fields__``
    property (which raises under the ``filterwarnings=error`` config), and so
    framework-injected instance attributes are excluded (only real overrides). A ``staticmethod`` that is
    not an ``@override`` is a product-only hook core reads by name: ``test_patch_hooks`` pins that none is a core member.
    """
    names: set[str] = set()
    for klass in owner.__mro__:
        for name, value in vars(klass).items():
            if (
                not name.startswith("_")
                and callable(value)
                and (getattr(value, "__override__", False) or not isinstance(value, staticmethod))
            ):
                names.add(name)
    return names


def _contract_checked(owner: type, name: str) -> bool:
    """Whether *name* on *owner* is subject to the override-contract check.

    A hook class is a pure hook interface, so every public method is contract-checked; the overlay and the
    config also carry non-hook helpers, so only hook-prefixed names are checked there.
    """
    if owner not in {DefaultOverlay, type(DefaultOverlay().config)}:
        return True
    return _is_hook_name(name)


class TestOverlayComposition:
    def test_entry_point_overlay_inherits_overlay_base_and_hook_classes_only(self) -> None:
        for cls in _entry_point_overlay_classes():
            bases = [b.__name__ for b in cls.__bases__]
            assert "OverlayBase" in bases, f"{cls.__name__} must inherit OverlayBase, got {bases}"
            others = [name for name in bases if name != "OverlayBase" and not name.endswith("Hooks")]
            assert not others, f"{cls.__name__} inherits {others}: only OverlayBase and *Hooks classes belong here"

    def test_no_mixin_anywhere_in_mro(self) -> None:
        for cls in _entry_point_overlay_classes():
            mixins = [c.__name__ for c in cls.__mro__ if c.__name__.endswith("Mixin")]
            assert not mixins, f"{cls.__name__} MRO still contains mixins: {mixins}"

    def test_overlay_is_an_overlay_base(self) -> None:
        for cls in _entry_point_overlay_classes():
            assert issubclass(cls, OverlayBase)


class TestOverrideContract:
    """Introspection safety net for the composed-facet override contract.

    Composition-over-mixins removes the inheritance link that would catch a
    base-hook rename, so this introspection is the only safety net: every
    hook method on the default overlay and each composed facet must resolve to a
    real hook on its base class, and its parameter names must match the base.
    A base rename or a kwarg drift turns this RED instead of failing silently.
    """

    def test_every_hook_method_resolves_to_a_base_hook(self) -> None:
        orphans: list[str] = []
        for cname, (owner, base) in _factory_collaborators().items():
            for name in _static_public_methods(owner):
                if name in _OVERLAY_ONLY_METHODS or not _contract_checked(owner, name):
                    continue
                if not hasattr(base, name):
                    orphans.append(f"{cname}.{name}")
        assert not orphans, (
            "hook method(s) match no base hook on their facet/base class — a base "
            "hook was likely renamed (the override now overrides nothing), or this "
            "is a new overlay-only helper that must be added to _OVERLAY_ONLY_METHODS: "
            f"{sorted(set(orphans))}"
        )

    def test_hook_signatures_match_the_base(self) -> None:
        drift: list[str] = []
        for cname, (owner, base) in _factory_collaborators().items():
            for name in _static_public_methods(owner):
                if name in _OVERLAY_ONLY_METHODS or not _contract_checked(owner, name):
                    continue
                if not hasattr(base, name):
                    continue  # orphans are the other test's job
                try:
                    impl_params = _param_names(getattr(owner, name))
                    base_params = _param_names(getattr(base, name))
                except (TypeError, ValueError):
                    continue
                if impl_params != base_params:
                    drift.append(f"{cname}.{name}: impl {impl_params} vs base {base_params}")
        assert not drift, (
            "overlay hook parameter names drifted from the base hook — a caller "
            f"passing the base's kwargs would break at runtime: {drift}"
        )
