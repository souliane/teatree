"""Every locked read sits inside ``transaction.atomic()``.

On PostgreSQL ``select_for_update()`` takes row locks held until the enclosing transaction ends, and Django raises
``TransactionManagementError`` when no transaction is open. A call site outside ``atomic()`` therefore fails on the
first request that reaches it; this lane finds it at review time instead.

The census the live gate re-derives on every run **is** the audit record: a
reader asking "how many locked reads are there, and is each one covered?" runs
this lane rather than repeating the sweep by hand.
"""

from pathlib import Path

import pytest

from teatree.quality.catalog import AntiPatternEntry, load_catalog
from teatree.quality.select_for_update_audit import (
    CALLER_ATOMIC_PRAGMA,
    Coverage,
    LockedRead,
    audit_source,
    audit_tree,
    render,
    violation_reason,
    violations,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SRC = _REPO_ROOT / "src" / "teatree"


def _census() -> list[LockedRead]:
    return audit_tree([_SRC])


#: Call sites whose enclosing helper documents that its CALLER owns the
#: ``transaction.atomic()``. Pinned by file and helper so a new pragma exemption cannot be
#: added without a reviewed edit here — the pragma is deliberately cheap to
#: write and must not be cheap to normalise.
_DECLARED_CALLER_CONTRACT_SITES = frozenset(
    {
        ("core/management/commands/_workspace/ticket_intake.py", "locked_get_or_create_ticket"),
        ("core/managers_task_claim.py", "quiesce_fence_generation"),
        ("core/models/auto_review_dispatch.py", "_settle_replaced_task"),
        ("core/models/directive_dispatch.py", "_lock_directive"),
        ("core/models/dream_umbrella.py", "umbrella_ticket"),
        ("core/models/known_issue.py", "_record_reactive"),
        ("core/models/task_claim_identity.py", "locked_run_task"),
        ("core/models/task_handoff.py", "_admit_approved_step"),
        ("core/models/thread_binding.py", "_direction_row"),
        ("core/owner_dm/ticket_dm_delivery.py", "root_for_channel"),
        ("loop/shipping_hold_settle.py", "_apply_settlement"),
        ("loop/shipping_hold_settle.py", "_ignore_still_stands"),
        ("ops/management/commands/retire_foreign_review_requests.py", "_rows_for_manifest"),
        ("started_tickets/adoption.py", "_adopt_rowless"),
        ("started_tickets/dispatch.py", "_claim"),
        ("started_tickets/settle.py", "write_locked"),
        ("started_tickets/sweep.py", "apply"),
        ("ticket_intake/intake_start_gate.py", "_lift_skip"),
    }
)

#: The sweep found 162 locked reads. A floor well under that catches a scanner
#: that silently stops matching (a renamed AST field, a swallowed parse error)
#: without turning every new call site into a test edit.
_CENSUS_FLOOR = 120


def _reasons(source: str) -> list[str]:
    return [violation_reason(site) for site in audit_source(source, Path("<test>")) if violation_reason(site)]


def _coverages(source: str) -> list[Coverage]:
    return [site.coverage for site in audit_source(source, Path("<test>"))]


class TestLiveTreeIsCovered:
    """The gate: every locked read in ``src/teatree`` runs inside ``transaction.atomic()``."""

    def test_no_locked_read_escapes_atomic(self) -> None:
        offenders = violations(_census())
        rendered = "\n".join(f"  {render(site)}" for site in offenders)
        assert not offenders, (
            "locked read(s) outside transaction.atomic():\n"
            f"{rendered}\n"
            "Wrap the read-modify-write in transaction.atomic(), or declare the caller's "
            f"contract with a same-line `# {CALLER_ATOMIC_PRAGMA}` pragma."
        )

    def test_the_census_is_the_audit_record(self) -> None:
        census = _census()
        assert len(census) >= _CENSUS_FLOOR, f"the sweep found only {len(census)} locked reads — is the scanner blind?"

    def test_caller_contract_exemptions_are_the_declared_set(self) -> None:
        exempt = {
            (site.path.relative_to(_SRC).as_posix(), site.enclosing)
            for site in _census()
            if site.coverage is Coverage.CALLER_CONTRACT
        }
        assert exempt == _DECLARED_CALLER_CONTRACT_SITES

    def test_scan_skips_a_nonexistent_root(self) -> None:
        assert audit_tree([_REPO_ROOT / "does_not_exist"]) == []


class TestUncoveredReadsAreFlagged:
    """Anti-vacuity: the exact bug shapes go RED."""

    def test_module_level_locked_read_is_flagged(self) -> None:
        assert _reasons("row = Task.objects.select_for_update().get(pk=1)\n")

    def test_locked_read_in_a_plain_function_is_flagged(self) -> None:
        source = "def claim(pk):\n    return Task.objects.select_for_update().get(pk=pk)\n"
        assert _reasons(source) == ["outside transaction.atomic() — PostgreSQL raises, and no row lock would be held"]

    def test_a_nested_function_does_not_inherit_the_outer_atomic(self) -> None:
        # The closure may be called long after the with-block has committed.
        source = (
            "def outer(pk):\n"
            "    with transaction.atomic():\n"
            "        def inner():\n"
            "            return Task.objects.select_for_update().get(pk=pk)\n"
            "        return inner\n"
        )
        assert _reasons(source)

    def test_a_lambda_does_not_inherit_the_outer_atomic(self) -> None:
        source = (
            "def outer(pk):\n"
            "    with transaction.atomic():\n"
            "        return lambda: Task.objects.select_for_update().get(pk=pk)\n"
        )
        assert _coverages(source) == [Coverage.NONE]

    def test_an_unrelated_with_block_does_not_cover(self) -> None:
        source = "def claim(pk):\n    with suppress(Error):\n        Task.objects.select_for_update().get(pk=pk)\n"
        assert _reasons(source)


class TestLockOptionsInsideAtomicAreClean:
    """PostgreSQL honours ``skip_locked``, ``nowait`` and ``of``, so inside ``atomic()`` they are covered reads."""

    @pytest.mark.parametrize("option", ["skip_locked=True", "nowait=True", 'of=("self",)'])
    def test_an_option_inside_atomic_is_not_flagged(self, option: str) -> None:
        source = f"def sweep():\n    with transaction.atomic():\n        Task.objects.select_for_update({option})\n"
        assert _reasons(source) == []

    def test_an_option_outside_atomic_is_still_flagged(self) -> None:
        source = "def sweep():\n    Task.objects.select_for_update(skip_locked=True)\n"
        assert _reasons(source)


class TestCoveredReadsAreClean:
    """Anti-vacuity's other half: every covered shape stays GREEN."""

    def test_with_transaction_atomic_covers(self) -> None:
        source = "def claim(pk):\n    with transaction.atomic():\n        Task.objects.select_for_update().get(pk=pk)\n"
        assert _coverages(source) == [Coverage.ATOMIC_BLOCK]

    def test_atomic_with_a_using_alias_covers(self) -> None:
        source = (
            "def claim(pk):\n"
            '    with transaction.atomic(using="control"):\n'
            "        Task.objects.select_for_update().get(pk=pk)\n"
        )
        assert _coverages(source) == [Coverage.ATOMIC_BLOCK]

    def test_a_bare_imported_atomic_covers(self) -> None:
        source = "def claim(pk):\n    with atomic():\n        Task.objects.select_for_update().get(pk=pk)\n"
        assert _coverages(source) == [Coverage.ATOMIC_BLOCK]

    def test_an_async_with_atomic_covers(self) -> None:
        source = (
            "async def claim(pk):\n"
            "    async with transaction.atomic():\n"
            "        Task.objects.select_for_update().get(pk=pk)\n"
        )
        assert _coverages(source) == [Coverage.ATOMIC_BLOCK]

    def test_a_second_context_manager_beside_atomic_covers(self) -> None:
        source = (
            "def claim(pk):\n"
            "    with transaction.atomic(), conn.cursor() as cur:\n"
            "        Task.objects.select_for_update().get(pk=pk)\n"
        )
        assert _coverages(source) == [Coverage.ATOMIC_BLOCK]

    def test_the_atomic_decorator_covers(self) -> None:
        source = "@transaction.atomic\ndef claim(pk):\n    return Task.objects.select_for_update().get(pk=pk)\n"
        assert _coverages(source) == [Coverage.ATOMIC_DECORATOR]

    def test_the_called_atomic_decorator_covers(self) -> None:
        source = '@atomic(using="control")\ndef claim(pk):\n    return Task.objects.select_for_update().get(pk=pk)\n'
        assert _coverages(source) == [Coverage.ATOMIC_DECORATOR]

    def test_an_async_def_atomic_decorator_covers(self) -> None:
        source = "@transaction.atomic\nasync def claim(pk):\n    return Task.objects.select_for_update().get(pk=pk)\n"
        assert _coverages(source) == [Coverage.ATOMIC_DECORATOR]

    def test_a_source_with_no_locked_read_yields_no_sites(self) -> None:
        assert audit_source("def claim(pk):\n    return Task.objects.get(pk=pk)\n", Path("<test>")) == []


class TestCallerContractPragma:
    """The declared-contract escape, and the shapes it must not silently widen."""

    _PRAGMA_SOURCE = (
        "def locked_get(pk):\n"
        '    """Caller must be inside ``transaction.atomic()``."""\n'
        f"    return Task.objects.select_for_update().get(pk=pk)  # {CALLER_ATOMIC_PRAGMA}\n"
    )

    def test_the_pragma_clears_an_otherwise_uncovered_read(self) -> None:
        assert _coverages(self._PRAGMA_SOURCE) == [Coverage.CALLER_CONTRACT]
        assert _reasons(self._PRAGMA_SOURCE) == []

    def test_the_pragma_is_honoured_anywhere_in_a_multi_line_call(self) -> None:
        # The call's own lines, not just the one ``node.lineno`` reports.
        source = (
            "def locked_get(pk):\n"
            "    return Task.objects.select_for_update(\n"
            '        of=("self",),\n'
            f"    ).get(pk=pk)  # {CALLER_ATOMIC_PRAGMA}\n"
        )
        assert _coverages(source) == [Coverage.CALLER_CONTRACT]

    def test_an_unrelated_trailing_comment_does_not_clear_the_read(self) -> None:
        source = "def claim(pk):\n    return Task.objects.select_for_update().get(pk=pk)  # locked re-read\n"
        assert _coverages(source) == [Coverage.NONE]


class TestTheCatalogEntryPointsHere:
    """The anti-pattern catalog names this lane as the entry's mechanizer.

    ``tests/quality/test_catalog.py`` can only check that the name is
    allowlisted; this is the other half — the entry exists and names this audit.
    """

    def test_the_entry_names_this_lane_as_its_linter(self) -> None:
        entry: AntiPatternEntry = next(
            entry for entry in load_catalog() if entry.id == "locked-read-the-backend-cannot-honour"
        )
        assert entry.linter == "select-for-update-audit"


class TestRendering:
    def test_render_names_the_file_the_function_and_the_reason(self) -> None:
        site = audit_source("def claim(pk):\n    Task.objects.select_for_update()\n", Path("a/b.py"))[0]
        assert render(site) == f"a/b.py:2 in claim() — {violation_reason(site)}"

    def test_render_of_a_covered_site_states_it_is_covered(self) -> None:
        source = "def claim(pk):\n    with transaction.atomic():\n        Task.objects.select_for_update()\n"
        assert "covered by transaction.atomic()" in render(audit_source(source, Path("a/b.py"))[0])

    def test_a_module_level_read_renders_its_scope(self) -> None:
        site = audit_source("Task.objects.select_for_update()\n", Path("a/b.py"))[0]
        assert site.enclosing == "<module>"
