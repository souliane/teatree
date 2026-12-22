"""A merge the factory itself sent, as its forge-write ledger records one."""

from teatree.forge_writes.routes import MERGE
from teatree.ops.models import ForgeWrite


def factory_sent_merge(slug: str, pr_id: int, *, status: str = ForgeWrite.Status.LANDED) -> None:
    ForgeWrite.objects.create(
        method="PUT", kind=MERGE, item_kind="mr", item_iid=pr_id, project_path=slug, status=status
    )
