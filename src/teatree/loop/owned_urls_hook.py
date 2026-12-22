from collections.abc import Callable, Iterable

from teatree.utils.overlay_reader import all_overlays


def get_owned_urls_hook() -> Callable[[Iterable[str]], list[str]] | None:
    hooks = (overlay.owned_urls for overlay in all_overlays().values())
    return next((hook for hook in hooks if hook is not None), None)
