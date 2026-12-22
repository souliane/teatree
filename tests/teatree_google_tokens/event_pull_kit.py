import base64
import json as jsonlib
from pathlib import Path

import httpx
import pytest

from teatree.backends.pubsub import PubsubSubscription
from teatree.google_tokens import broker_client
from teatree.seam_default import config as overlay_config


def worker_reads_event(socket_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(broker_client, "GITLAB_EVENTS_SOCKET", socket_path)
    source = overlay_config.DefaultOverlayConfig("t3-teatree").get_pubsub_token_source()
    event = {"object_kind": "merge_request", "object_attributes": {"action": "open"}}
    sent = []

    def post(client, url, *, json, headers):
        sent.append((url, json, headers))
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={
                "receivedMessages": [
                    {
                        "ackId": "synthetic-ack",
                        "message": {
                            "messageId": "synthetic-event",
                            "data": base64.b64encode(jsonlib.dumps(event).encode()).decode(),
                        },
                    }
                ],
            },
        )

    monkeypatch.setattr(httpx.Client, "post", post)
    received = PubsubSubscription(
        "projects/synthetic-project/subscriptions/factory-events", scanner="gitlab_events", token_source=source
    ).pull(1)
    assert len(received) == 1
    assert received[0].ack_id == "synthetic-ack"
    assert jsonlib.loads(received[0].data) == event
    assert len(sent) == 1
    assert sent[0][2]["Authorization"] == "Bearer synthetic-broker-token"
