"""The first-class :class:`Variant` value object.

A worktree's *variant* is a per-tenant flavour of an overlay's data — its data snapshot
and settings key off it. The tenant, snapshot and credentials names are derived once.
:meth:`OverlayBase.resolve_variant` is the single seam that turns a variant *name* into
a fully-resolved :class:`Variant`; no overlay hook takes a raw ``variant: str``. Core
reads ``variant.canonical_tenant`` / ``variant.dslr_snapshot_name`` /
``variant.e2e_credentials_key`` off the resolved object, never rebuilding them from the
name itself.
"""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Variant:
    """A fully-resolved worktree variant (tenant, language, snapshot, creds).

    ``canonical_tenant`` collapses an alias variant onto its parent's tenant
    (a child variant whose data is identical to its parent shares snapshots),
    which is why it is a resolved field rather than something a caller derives
    from ``name`` with a prefix rule.
    """

    name: str
    canonical_tenant: str
    default_language: str = ""
    dslr_snapshot_name: str = ""
    e2e_credentials_key: str = ""

    @classmethod
    def bare(cls, name: str) -> "Variant":
        """A pass-through variant whose tenant is the name verbatim.

        The default an overlay with no per-tenant prefix / alias / snapshot
        scheme resolves to: the tenant *is* the variant name, with no DSLR
        snapshot or E2E credentials key derived. An empty ``name`` yields the
        empty variant (``canonical_tenant == ""``), which callers filter out.
        """
        return cls(name=name, canonical_tenant=name)
