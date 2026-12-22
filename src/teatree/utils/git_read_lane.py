"""The read lane: one git process given the GitHub read helper on its own command line, with no inherited config.

The helper reaches git only through the ``-c`` options of the call that asks for it, so no variable or config a
process or a repository sets can turn it on; what it may serve is decided by the identity ladder's read-only rung.
"""

import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

from teatree.utils.forge import FORGE_HOSTS

#: git runs a helper with a fixed PATH, so it is named by the absolute path of this installation's t3.
READ_HELPER: Final = f"{Path(sys.executable).with_name('t3')} teatree factory_secrets git-credential"
#: No system or global config reaches the call: no inherited helper, URL rewrite, proxy or TLS setting.
ISOLATED_CONFIG: Final = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
_HOST: Final = FORGE_HOSTS["github"]


def read_helper(helper: str = READ_HELPER) -> str:
    """The shell helper that names the repository to *helper* by its URL, for an https request to GitHub alone."""
    return (
        '!f() { test "$1" = get || return 0; s=; h=; p=; while IFS== read -r k v; do '
        'case "$k" in protocol) s=$v;; host) h=$v;; path) p=$v;; esac; done; '
        f'test "$s" = https && test "$h" = {_HOST} && test -n "$p" && exec {helper} "https://{_HOST}/$p" get; }}; f'
    )


@dataclass(frozen=True, slots=True)
class GitHubReadLane:
    helper: str = READ_HELPER

    @staticmethod
    def admits(url: str) -> bool:
        """An ``https://github.com/<owner>/<name>`` address and nothing else: no userinfo, port, query or fragment."""
        parts = urlsplit(url)
        owner, _, name = parts.path.strip("/").removesuffix(".git").partition("/")
        exact = parts.scheme == "https" and parts.netloc == _HOST and not (parts.query or parts.fragment)
        return exact and bool(owner) and bool(name) and "/" not in name

    def options(self) -> list[str]:
        """``-c`` pairs for git itself: the empty helper first drops every helper a config could still name."""
        pairs = (
            "credential.helper=",
            f"credential.helper={read_helper(self.helper)}",
            "credential.useHttpPath=true",
            "http.sslVerify=true",
            "http.proxy=",
        )
        return [arg for pair in pairs for arg in ("-c", pair)]

    @staticmethod
    def env(base: Mapping[str, str]) -> dict[str, str]:
        return {**base, **ISOLATED_CONFIG}
