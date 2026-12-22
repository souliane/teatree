"""Install a forge where the review publication resolves it, as a deployment's overlay credential does."""

from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import patch


@contextmanager
def publishing_to[F](forge: F) -> Iterator[F]:
    with patch("teatree.core.review.verdict_findings_publish._resolve_backend", return_value=forge):
        yield forge
