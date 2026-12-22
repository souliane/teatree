from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from teatree.cli.review.post_impl import resolve_discussion_impl
from teatree.forge_writer.policy import PolicyRefusalError, admit
from teatree.forge_writer.relay import ForgeWriterRefusedError

ENCODED = "org%2Frepo"


def _writer_put(endpoint: str, payload: dict[str, object] | None = None) -> int:
    try:
        admit("PUT", endpoint, allow_user=True)
    except PolicyRefusalError as exc:
        raise ForgeWriterRefusedError(str(exc)) from exc
    return 200


class TestReviewResolveThroughWriter:
    @pytest.mark.django_db
    @pytest.mark.parametrize("resolved", [True, False])
    def test_resolve_discussion_passes_the_forge_writer_policy(self, *, resolved: bool) -> None:
        api = MagicMock()
        api.put_status.side_effect = _writer_put
        api.get_json.side_effect = lambda _endpoint: {"notes": [{"resolvable": True, "resolved": resolved}]}
        service = SimpleNamespace(_get_api=lambda: api, _resolve_base_url=lambda: "https://gitlab.com/api/v4")

        message, code = resolve_discussion_impl(service, "org/repo", 1, "abc123", resolved=resolved, encoded=ENCODED)

        assert (message, code) == (f"OK resolved={resolved}", 0)
        endpoint, payload = api.put_status.call_args.args
        assert endpoint == f"projects/{ENCODED}/merge_requests/1/discussions/abc123"
        assert payload == {"resolved": resolved}
