"""A stand-in decision API, and the settings and key that point the factory at it."""

import json
from collections.abc import Callable, Generator
from contextlib import contextmanager
from types import MappingProxyType
from unittest.mock import patch

import httpx2
from pydantic_ai.models import override_allow_model_requests

from teatree.agents import decision
from teatree.agents.decision import MAX_INPUT_TOKENS, Kind, KindPolicy
from teatree.config.settings_agent import DECISION_MODEL_KEY_ENTRY
from teatree.core.models import ConfigSetting
from teatree.core.telemetry.decision_record import checked_decision_observations
from teatree.utils.secrets import write_pass

URL = "http://decision-model.example.invalid:8080"
KEY = "placeholder-decision-model-key"
# Measured on the backend: fenced JSON ran at 2.54 UTF-8 bytes a token, the densest text it was sent.
_DENSEST_CHARS_PER_TOKEN = 2.54
# A request leaves at least a tenth of the window free, for text denser than any measured.
REQUEST_TOKENS_AT_MOST = MAX_INPUT_TOKENS * 9 // 10

type Reply = Callable[[httpx2.Request], httpx2.Response]


def choosing(
    choice: str, probabilities: dict[str, float], *, confidence: float | None = None, input_tokens: int = 600
) -> Reply:
    """A digit names the request's criteria by 1-based position, unclear last; any other text is sent as it is."""

    def reply(request: httpx2.Request) -> httpx2.Response:
        criteria = list(json.loads(request.content)["questions"]["decision"]["criteria"])

        def label(digit: str) -> str:
            return criteria[int(digit) - 1] if digit.isdigit() and 0 < int(digit) <= len(criteria) else digit

        answer = {
            "type": "choice",
            "choice": label(choice),
            "confidence": probabilities.get(choice, 0.0) if confidence is None else confidence,
            "probabilities": {label(digit): value for digit, value in probabilities.items()},
        }
        usage = {"input_tokens": input_tokens, "output_tokens": 1}
        return answering({"model": "decision", "answers": {"decision": answer}, "usage": usage})(request)

    return reply


def answering(payload: object, status: int = 200) -> Reply:
    def reply(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status, text=json.dumps(payload), headers={"Content-Type": "application/json"})

    return reply


def raising(failure: Exception) -> Reply:
    def reply(_request: httpx2.Request) -> httpx2.Response:
        raise failure

    return reply


@contextmanager
def trusted(kind: Kind = Kind.OPTION, threshold: float = 0.9) -> Generator[None]:
    """The kind decides from *threshold*, as once the replay has set it."""
    kinds = MappingProxyType({**decision.KINDS, kind: KindPolicy(asked=True, threshold=threshold)})
    with patch.object(decision, "KINDS", kinds):
        yield


class DecisionModelStub:
    def __init__(self, reply: Reply | None = None) -> None:
        self.reply = reply or choosing("3", {"3": 1.0})
        self.requests: list[httpx2.Request] = []

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return self.reply(request)

    @property
    def bodies(self) -> list[dict]:
        return [json.loads(request.content) for request in self.requests]

    @contextmanager
    def serving(self, mode: str, *, url: str | None = URL, key: str = KEY) -> Generator["DecisionModelStub"]:
        """With no *url* the shipped backend is asked, as on an instance that only turned the mode on."""
        ConfigSetting.objects.set_value("decision_model", mode)
        if url is not None:
            ConfigSetting.objects.set_value("decision_model_url", url)
            ConfigSetting.objects.set_value("decision_model_name", "clef-2")
        if key:
            write_pass(DECISION_MODEL_KEY_ENTRY, key)
        with (
            patch.object(
                httpx2.AsyncHTTPTransport,
                "handle_async_request",
                httpx2.MockTransport(self._handle).handle_async_request,
            ),
            override_allow_model_requests(allow_model_requests=True),
        ):
            yield self
            wait_for_comparison()


def wait_for_comparison() -> None:
    decision.COMPARISONS.wait()


def backend_tokens(body: dict) -> float:
    """The tokens the backend counts for a request at its densest measured text, a UTF-8 byte read as a character."""
    question = json.dumps(body["questions"]["decision"], ensure_ascii=False)
    return len((body["state"] + question).encode()) / _DENSEST_CHARS_PER_TOKEN


def recorded_rows() -> list[dict]:
    return checked_decision_observations().rows
