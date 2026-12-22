import json
from copy import deepcopy
from typing import Any, cast

import httpx2
from google.auth.credentials import Credentials
from inline_snapshot import get_snapshot_value, snapshot
from pydantic_ai.messages import ModelRequest, ModelResponse, UserPromptPart
from pydantic_ai.models import Model, ModelRequestParameters


class FakeCredentials(Credentials):
    def refresh(self, request: object) -> None:
        del request
        self.token = "synthetic-unit-test-token"


def replay_data() -> dict[str, Any]:
    return cast(
        "dict[str, Any]",
        deepcopy(
            get_snapshot_value(
                snapshot(
                    {
                        "success": {
                            "id": "msg_synthetic",
                            "type": "message",
                            "role": "assistant",
                            "model": "claude-opus-5-5",
                            "content": [{"type": "text", "text": "OK"}],
                            "stop_reason": "end_turn",
                            "stop_sequence": None,
                            "usage": {"input_tokens": 3, "output_tokens": 1},
                        },
                        "refusal": {"error": {"type": "synthetic_error", "message": "synthetic provider refusal"}},
                        "metered_record": {
                            "model": "claude-opus-5-5",
                            "region": "eu",
                            "endpoint": "aiplatform.eu.rep.googleapis.com",
                            "prompt_tokens": 1_000_000,
                            "completion_tokens": 1,
                            "cost_usd": None,
                            "status": "ok",
                        },
                    }
                ),
                which="old",
            )
        ),
    )


def reply(
    status: int, *, headers: dict[str, str] | None = None, stream: bool = True, body: dict[str, Any] | None = None
) -> httpx2.Response:
    data = replay_data()
    body = body if body is not None else data["success" if status == 200 else "refusal"]
    if status != 200 or not stream:
        return httpx2.Response(status, json=body, headers=headers)
    message = body | {
        "content": [],
        "stop_reason": None,
        "usage": {"input_tokens": body["usage"]["input_tokens"], "output_tokens": 0},
    }
    events = [
        {"type": "message_start", "message": message},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": body["content"][0]["text"]},
        },
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
            "usage": {"output_tokens": body["usage"]["output_tokens"]},
        },
        {"type": "message_stop"},
    ]
    wire = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)
    return httpx2.Response(status, text=wire, headers={"content-type": "text/event-stream", **(headers or {})})


async def ask(model: Model) -> ModelResponse:
    return await model.request([ModelRequest(parts=[UserPromptPart("Say OK")])], None, ModelRequestParameters())
