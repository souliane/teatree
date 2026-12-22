"""What each provider answers on the wire, so one scripted conversation drives every backend with no network."""

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx2

NO_RETRY = {"x-should-retry": "false"}
SERVED_ANSWER = "OK"


class Wire(Protocol):
    served_model: str

    def text(self, text: str, *, input_tokens: int = 3, output_tokens: int = 1) -> httpx2.Response: ...

    def tool_call(self, name: str, arguments: dict[str, Any], *, input_tokens: int = 3) -> httpx2.Response: ...

    def failure(self, status: int, message: str, *, retry_after: str | None = None) -> httpx2.Response: ...


def _sse(events: list[dict[str, Any]], *, named: bool) -> str:
    return "".join(
        (f"event: {event['type']}\n" if named else "") + f"data: {json.dumps(event)}\n\n" for event in events
    ) + ("" if named else "data: [DONE]\n\n")


def _stream(wire: str, headers: dict[str, str] | None = None) -> httpx2.Response:
    return httpx2.Response(200, text=wire, headers={"content-type": "text/event-stream", **(headers or {})})


@dataclass(frozen=True)
class AnthropicWire:
    served_model: str = "claude-opus-5-5"

    def _message(self, usage: dict[str, int]) -> dict[str, Any]:
        return {
            "id": "msg_synthetic",
            "type": "message",
            "role": "assistant",
            "model": self.served_model,
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": usage,
        }

    def _events(self, block: dict[str, Any], delta: dict[str, Any], stop: str, usage: dict[str, int]) -> str:
        return _sse(
            [
                {
                    "type": "message_start",
                    "message": self._message({"input_tokens": usage["input_tokens"], "output_tokens": 0}),
                },
                {"type": "content_block_start", "index": 0, "content_block": block},
                {"type": "content_block_delta", "index": 0, "delta": delta},
                {"type": "content_block_stop", "index": 0},
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": stop, "stop_sequence": None},
                    "usage": {"output_tokens": usage["output_tokens"]},
                },
                {"type": "message_stop"},
            ],
            named=True,
        )

    def text(self, text: str, *, input_tokens: int = 3, output_tokens: int = 1) -> httpx2.Response:
        usage = {"input_tokens": input_tokens, "output_tokens": output_tokens}
        return _stream(
            self._events({"type": "text", "text": ""}, {"type": "text_delta", "text": text}, "end_turn", usage)
        )

    def tool_call(self, name: str, arguments: dict[str, Any], *, input_tokens: int = 3) -> httpx2.Response:
        usage = {"input_tokens": input_tokens, "output_tokens": 1}
        block = {"type": "tool_use", "id": "toolu_synthetic", "name": name, "input": {}}
        delta = {"type": "input_json_delta", "partial_json": json.dumps(arguments)}
        return _stream(self._events(block, delta, "tool_use", usage))

    def failure(self, status: int, message: str, *, retry_after: str | None = None) -> httpx2.Response:
        kind = {401: "authentication_error", 403: "permission_error", 404: "not_found_error", 429: "rate_limit_error"}
        body = {
            "type": "error",
            "error": {
                "type": kind.get(status, "overloaded_error" if status == 529 else "api_error"),
                "message": message,
            },
        }
        if status == 400:
            body["error"]["type"] = "invalid_request_error"
        headers = {**NO_RETRY, **({"retry-after": retry_after} if retry_after else {})}
        return httpx2.Response(status, json=body, headers=headers)


@dataclass(frozen=True)
class OpenAIWire:
    served_model: str = "gpt-6.1-sol"

    def _chunk(self, choices: list[dict[str, Any]], usage: dict[str, int] | None = None) -> dict[str, Any]:
        chunk: dict[str, Any] = {
            "id": "chatcmpl-synthetic",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": self.served_model,
            "choices": choices,
        }
        return chunk | ({"usage": usage} if usage else {})

    def _usage(self, input_tokens: int, output_tokens: int) -> dict[str, int]:
        return {
            "prompt_tokens": input_tokens,
            "completion_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
        }

    def _events(self, delta: dict[str, Any], finish: str, usage: dict[str, int]) -> str:
        events = [
            self._chunk([{"index": 0, "delta": {"role": "assistant", **delta}, "finish_reason": None}]),
            self._chunk([{"index": 0, "delta": {}, "finish_reason": finish}]),
            self._chunk([], usage),
        ]
        return "".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n"

    def text(self, text: str, *, input_tokens: int = 3, output_tokens: int = 1) -> httpx2.Response:
        return _stream(self._events({"content": text}, "stop", self._usage(input_tokens, output_tokens)))

    def tool_call(self, name: str, arguments: dict[str, Any], *, input_tokens: int = 3) -> httpx2.Response:
        call = {
            "index": 0,
            "id": "call_synthetic",
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)},
        }
        return _stream(self._events({"tool_calls": [call]}, "tool_calls", self._usage(input_tokens, 1)))

    def failure(self, status: int, message: str, *, retry_after: str | None = None) -> httpx2.Response:
        code = {401: "invalid_api_key", 403: "access_denied", 404: "model_not_found", 429: "rate_limit_exceeded"}.get(
            status
        )
        kind = "invalid_request_error" if status in {400, 404} else "server_error"
        body = {"error": {"message": message, "type": kind, "code": code}}
        headers = {**NO_RETRY, **({"retry-after": retry_after} if retry_after else {})}
        return httpx2.Response(status, json=body, headers=headers)


@dataclass
class Script:
    """Answers each request with the next scripted reply and keeps the requests it saw."""

    replies: Iterator[Callable[[], httpx2.Response]]
    seen: list[httpx2.Request] = field(default_factory=list)

    @classmethod
    def of(cls, *replies: Callable[[], httpx2.Response]) -> "Script":
        return cls(iter(replies))

    def transport(self) -> httpx2.MockTransport:
        def handle(request: httpx2.Request) -> httpx2.Response:
            self.seen.append(request)
            return next(self.replies)()

        return httpx2.MockTransport(handle)
