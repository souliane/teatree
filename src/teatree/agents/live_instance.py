"""The factory instance this worker's live sessions speak for, so runs on two instances are told apart."""

from django.core.exceptions import ImproperlyConfigured

from teatree.core.overlay_loader import get_all_overlays


def instance_name() -> str:
    """The first name an overlay's ``runtime.instance_name`` gives; empty when none names this box."""
    try:
        hooks = [overlay.instance_name for overlay in get_all_overlays().values()]
    except ImproperlyConfigured:
        return ""
    return next(filter(None, (hook() for hook in hooks if hook is not None)), "")
