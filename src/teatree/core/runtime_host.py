"""Where the factory's worker and loops may run: Kubernetes pods only."""

import os

from teatree.deploy_roles import KUBERNETES_HOST_VARIABLE

KUBERNETES_ONLY_REFUSAL = (
    f"the factory worker and its loops run only on Kubernetes ({KUBERNETES_HOST_VARIABLE} is not set here). "
    "A session uses the factory through the plugin and the MCP server."
)


def require_kubernetes() -> None:
    if not os.environ.get(KUBERNETES_HOST_VARIABLE):
        raise SystemExit(KUBERNETES_ONLY_REFUSAL)
