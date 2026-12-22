"""A read of a resource that does not exist is answered as not found and never takes the project away from the bot."""

from collections.abc import Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from unittest.mock import MagicMock, patch
from urllib.parse import quote

import httpx
import pytest

from teatree.forge_client.forge_read import read_json
from teatree.forge_identity import Action, Kind, Refusal, resolve
from teatree.ops.models import CapabilityFact, ForgeWrite
from tests._forge_identity_kit import FACTORY, IdentityCase

PATH = f"projects/{quote(FACTORY, safe='')}/repository/branches/gone"
PROJECT_ENDPOINT = f"/projects/{quote(FACTORY, safe='')}"


def _answers(project: int | Exception) -> AbstractContextManager[MagicMock]:
    """The calls the identity ladder makes: the project itself, the signed-in user and the member level."""

    def get(url: str, **_kwargs: object) -> httpx.Response:
        request = httpx.Request("GET", url)
        if isinstance(project, Exception) and url.endswith(PROJECT_ENDPOINT):
            raise project
        if url.endswith(PROJECT_ENDPOINT):
            return httpx.Response(project, json={}, request=request)
        body = {"id": 71, "username": "factory-bot"} if url.endswith("/user") else {"access_level": 30}
        return httpx.Response(200, json=body, request=request)

    return patch("teatree.forge_client.pool.api.get", side_effect=get)


@contextmanager
def _resource_is_missing() -> Iterator[None]:
    @contextmanager
    def stream(method: str, url: str, **_kwargs: object) -> Iterator[httpx.Response]:
        yield httpx.Response(404, json={"message": "404 Not Found"}, request=httpx.Request(method, url))

    with patch("teatree.forge_client.pool.api.stream", side_effect=stream):
        yield


class TestAResourceThatIsNotThere(IdentityCase):
    def setUp(self) -> None:
        super().setUp()
        with ExitStack() as stack:
            self.user_store = stack.enter_context(patch("teatree.utils.secrets.read_pass", return_value=""))
            self.announced = stack.enter_context(patch("teatree.forge_writes.log_line.post_text"))
            self.addCleanup(stack.pop_all().close)

    def test_the_run_gets_a_not_found_and_no_fact_or_request_is_recorded(self) -> None:
        with _answers(200), _resource_is_missing(), pytest.raises(httpx.HTTPStatusError) as raised:
            read_json(PATH, why="look for the branch")
        assert raised.value.response.status_code == httpx.codes.NOT_FOUND
        assert not CapabilityFact.objects.filter(capable=False).exists()
        assert not ForgeWrite.objects.filter(kind="capability_missing").exists()

    def test_the_next_run_still_reads_as_the_bot_without_asking_for_a_per_user_credential(self) -> None:
        with _answers(200):
            with _resource_is_missing(), pytest.raises(httpx.HTTPStatusError):
                read_json(PATH, why="first run looks for a branch that is gone")
            second = resolve(FACTORY, Action.READ)
        assert second.kind is Kind.BOT_ACCOUNT
        self.user_store.assert_not_called()

    def test_a_probe_that_cannot_answer_is_still_a_not_found_and_records_no_fact(self) -> None:
        with _answers(200):
            resolve(FACTORY, Action.READ)
        with _answers(httpx.ReadTimeout("down")), _resource_is_missing(), pytest.raises(httpx.HTTPStatusError):
            read_json(PATH, why="the project endpoint does not answer")
        assert CapabilityFact.objects.get().capable
        assert not ForgeWrite.objects.filter(kind="capability_missing").exists()

    @pytest.mark.usefixtures("write_log_channel")
    def test_a_project_that_answers_404_on_its_own_endpoint_is_refused_recorded_and_announced(self) -> None:
        with _answers(200):
            resolve(FACTORY, Action.READ)
        with _answers(404), _resource_is_missing(), pytest.raises(Refusal, match="the project itself"):
            read_json(PATH, why="the project is gone for the bot")
        fact = CapabilityFact.objects.get()
        assert (fact.capable, fact.reason) == (False, "GitLab answered HTTP 404")
        [request] = ForgeWrite.objects.filter(kind="capability_missing")
        assert request.status == ForgeWrite.Status.REFUSED
        self.announced.assert_called_once()
