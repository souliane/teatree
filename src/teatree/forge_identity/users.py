from teatree.core.models import OperatorIdentity
from teatree.operators.operator_handle import canonical_handle
from teatree.ops.models import Operator


class ConfiguredOperators:
    @staticmethod
    def resolve() -> str:
        return canonical_handle(Operator.objects.merge_account_handle())

    @staticmethod
    def forge_login(handle: str, forge: str) -> str:
        """The login the registry records for *handle* on *forge*; empty when the person registered none there."""
        row = OperatorIdentity.objects.of(f"gitlab:{handle}", active=True) if handle else None
        other = row.on(forge) if row else None
        return canonical_handle(other.handle) if other else ""

    @staticmethod
    def admins() -> frozenset[str]:
        return frozenset(canonical_handle(handle) for handle in Operator.objects.admin_handles())
