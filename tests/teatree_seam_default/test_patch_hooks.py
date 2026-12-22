from collections import Counter
from collections.abc import Iterable
from itertools import chain

from teatree.core.overlays.connectors import ConnectorHooks
from teatree.core.overlays.e2e import E2eHooks
from teatree.core.overlays.metadata import MetadataHooks
from teatree.core.overlays.provisioning import ProvisioningHooks
from teatree.core.overlays.review import ReviewHooks
from teatree.core.overlays.runtime import RuntimeHooks
from teatree.instance_packages import INSTANCE_DIRS, INSTANCE_MODULES
from teatree.seam_default.overlay import DefaultOverlay
from tests._factory_owned import REPO_ROOT

FACET_BASES = {
    "metadata": MetadataHooks,
    "provisioning": ProvisioningHooks,
    "runtime": RuntimeHooks,
    "e2e": E2eHooks,
    "review": ReviewHooks,
    "connectors": ConnectorHooks,
}
FACETS_WITH_HOOKS = ("metadata", "provisioning", "runtime", "review", "connectors")


def public(names: Iterable[str]) -> set[str]:
    return {name for name in names if not name.startswith("_")}


def hooks_by_class(facet: object, base: type, *, module: str | tuple[str, ...] = "") -> list[set[str]]:
    return [
        {
            name
            for name, member in vars(klass).items()
            if not name.startswith("_")
            and not getattr(member, "__override__", False)
            and (isinstance(member, staticmethod) or not callable(member))
        }
        for klass in type(facet).__mro__
        if issubclass(klass, base) and klass is not base and klass.__module__.startswith(module)
    ]


class TestAHookIsAMemberOfItsHookClass:
    def test_nothing_is_installed_on_an_overlay_instance(self) -> None:
        assert public(vars(DefaultOverlay())) == {"config"}

    def test_every_hook_class_that_carries_hooks_declares_them_on_its_class(self) -> None:
        overlay = DefaultOverlay()

        assert all(any(hooks_by_class(overlay, FACET_BASES[name])) for name in FACETS_WITH_HOOKS)

    def test_a_hook_name_is_defined_by_exactly_one_class(self) -> None:
        overlay = DefaultOverlay()

        defined = Counter(chain.from_iterable(hooks_by_class(overlay, object, module=INSTANCE_MODULES)))

        assert [name for name, count in defined.items() if count > 1] == []


class TestNoPatchMachineryIsLeft:
    def test_the_patch_hooks_package_is_gone(self) -> None:
        packages = [REPO_ROOT / directory / "patch_hooks" for directory in INSTANCE_DIRS]

        assert not [package for package in packages if (package / "__init__.py").exists()]
        assert not [package for package in packages if (package / "errors.py").exists()]
