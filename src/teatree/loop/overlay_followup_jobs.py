"""Bounded overlay follow-up hook selection and preview exclusion."""

import logging
from collections.abc import Generator, Iterable
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from threading import Lock, Thread
from typing import TYPE_CHECKING

from teatree.core.backend_factory import OverlayBackends
from teatree.core.models.scanner_fault import ScannerFault
from teatree.core.overlays.review import ReviewHooks
from teatree.loop.job_identity import SWEEP_SCANNER_NAMES, _ScannerJob
from teatree.loop.scanners.base import Scanner, ScanSignal
from teatree.utils.thread_db import close_thread_db_connections

if TYPE_CHECKING:
    from teatree.core.overlay import OverlayBase

logger = logging.getLogger(__name__)
HOOK_DEADLINE_SECONDS = 20.0
# Captured at import: a rebound or wrapped base method then counts as an override, not as the default.
_DEFAULT_FOLLOWUP_HOOK = ReviewHooks.get_followup_scanners
_SKIPPED_HOOKS: ContextVar[list[str] | None] = ContextVar("skipped_overlay_followup_hooks", default=None)
# Retain one timed-out call per overlay so repeated ticks cannot spawn unbounded hook threads.
_INFLIGHT_HOOKS: dict[str, Future[list[Scanner]]] = {}
_HOOK_LOCK = Lock()


def reset_inflight_hooks() -> None:
    with _HOOK_LOCK:
        _INFLIGHT_HOOKS.clear()


@contextmanager
def skip_overlay_followup_hooks() -> Generator[list[str]]:
    skipped: list[str] = []
    token = _SKIPPED_HOOKS.set(skipped)
    try:
        yield skipped
    finally:
        _SKIPPED_HOOKS.reset(token)


class OverlayHookRefusalError(Exception):
    """A rejected hook result is reported as a scanner failure."""


class _RefusedOverlayFollowupScanners:
    colleague_action = None
    name = "overlay_followup_scanners"

    def __init__(self, reason: str) -> None:
        self.reason = reason

    def scan(self) -> list[ScanSignal]:
        raise OverlayHookRefusalError(self.reason)


class _HookCallError(Exception):
    """Keep the hook's original exception available across the selection thread."""

    def __init__(self, original: BaseException) -> None:
        self.original = original


def _start_or_await_hook_call(backend: OverlayBackends, overlay: "OverlayBase") -> list[Scanner]:
    with _HOOK_LOCK:
        future = _INFLIGHT_HOOKS.get(backend.name)
        if future is None or future.done():
            future = Future()
            _INFLIGHT_HOOKS[backend.name] = future
            context = copy_context()

            def invoke() -> None:
                try:
                    future.set_result(list(overlay.get_followup_scanners(backend)))
                except BaseException as exc:
                    logger.exception("Overlay %s follow-up scanner hook raised", backend.name)
                    future.set_exception(_HookCallError(exc))
                finally:
                    close_thread_db_connections()
                    with _HOOK_LOCK:
                        if _INFLIGHT_HOOKS.get(backend.name) is future:
                            del _INFLIGHT_HOOKS[backend.name]

            Thread(target=context.run, args=(invoke,), name=f"followup-hook-{backend.name}", daemon=True).start()
    return future.result(timeout=HOOK_DEADLINE_SECONDS)


def _validated_scanner_jobs(scanners: list[Scanner], tag: str, reserved_names: Iterable[str]) -> list[_ScannerJob]:
    used_names = {*reserved_names, *SWEEP_SCANNER_NAMES, _RefusedOverlayFollowupScanners.name}
    jobs: list[_ScannerJob] = []
    refusals: list[str] = []
    for scanner in scanners:
        try:
            valid = not isinstance(scanner, type) and isinstance(scanner, Scanner) and callable(scanner.scan)
            name = scanner.name if valid else None
        except BaseException as exc:
            logger.exception("Overlay %s follow-up scanner attribute access raised", tag)
            refusals.append(f"{type(exc).__name__}: {exc}")
            continue
        if not valid:
            refusals.append(f"Non-Scanner item: {type(scanner).__name__}")
            continue
        if not isinstance(name, str) or not name:
            refusals.append(f"Invalid scanner name: {name!r}")
        elif name in used_names:
            refusals.append(f"duplicate or reserved scanner name: {name}")
        else:
            jobs.append(_ScannerJob(scanner=scanner, overlay=tag, overlay_hook=True))
            used_names.add(name)
    if refusals:
        jobs.append(_ScannerJob(scanner=_RefusedOverlayFollowupScanners("; ".join(refusals)), overlay=tag))
    return jobs


def overlay_followup_jobs(backend: OverlayBackends, reserved_names: Iterable[str] = ()) -> list[_ScannerJob]:
    if backend.overlay is None:
        return []
    overlay = backend.overlay
    if getattr(overlay.get_followup_scanners, "__func__", overlay.get_followup_scanners) is _DEFAULT_FOLLOWUP_HOOK:
        return []
    tag = backend.name
    if (skipped := _SKIPPED_HOOKS.get()) is not None:
        # A custom hook may write to the forge before it returns scanners.
        skipped.append(_ScannerJob(scanner=_RefusedOverlayFollowupScanners(""), overlay=tag).label)
        return []

    try:
        scanners = _start_or_await_hook_call(backend, overlay)
    except TimeoutError:
        reason = f"hook timed out after {HOOK_DEADLINE_SECONDS}s"
        return [_ScannerJob(scanner=_RefusedOverlayFollowupScanners(reason), overlay=tag)]
    except _HookCallError as raised:
        exc = raised.original
        reason = f"{type(exc).__name__}: {exc}"
        return [_ScannerJob(scanner=_RefusedOverlayFollowupScanners(reason), overlay=tag)]

    jobs = _validated_scanner_jobs(scanners, tag, reserved_names)
    if not any(isinstance(job.scanner, _RefusedOverlayFollowupScanners) for job in jobs):
        _heal_hook_fault(_ScannerJob(scanner=_RefusedOverlayFollowupScanners(""), overlay=tag).label)
    return jobs


def _heal_hook_fault(label: str) -> None:
    # The refusal job only exists on a bad call, so the scan phase never heals its label itself.
    try:
        ScannerFault.objects.heal(label)
    except Exception:
        logger.exception("Could not heal scanner fault for %s", label)
