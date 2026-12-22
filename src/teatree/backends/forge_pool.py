"""The process-wide forge connection pool."""

import atexit
from functools import cache

from teatree.utils.forge_http import ForgeConnections, ForgeSession
from teatree.utils.overlay_reader import all_overlays

FORGE_POOL_MAX_CONNECTIONS = 4


@cache
def forge_connections() -> ForgeConnections:
    return ForgeConnections(max_connections=FORGE_POOL_MAX_CONNECTIONS)


def client_for_url(url: str) -> ForgeSession:
    from django.core.exceptions import ImproperlyConfigured

    try:
        hooks = (registered.forge_pool_client for registered in all_overlays().values())
        forge_pool_client = next(filter(None, hooks), None)
    except ImproperlyConfigured:
        forge_pool_client = None
    if forge_pool_client is None:
        return forge_connections().session_for(url)
    return ForgeSession(forge_connections(), forge_pool_client())


def close_forge_clients() -> None:
    if forge_connections.cache_info().currsize:
        forge_connections().close()
        forge_connections.cache_clear()


atexit.register(close_forge_clients)
