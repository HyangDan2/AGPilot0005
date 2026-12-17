"""Keep a verified raw result for its first dispatch and receipts thereafter."""

import hashlib
import json

from app.runtime.tool_evidence import project
from app.schemas.gateway import GatewayMessage


def test_consumed_document_is_offloaded_even_when_prompt_fits():
    original = "short exact bytes"
    receipt = {"reference": "receipt", "tool_call_id": "read",
               "sha256": hashlib.sha256(original.encode()).hexdigest(),
               "document": {"file_id": "doc", "range": {"start": 10, "end": 26}}}
    messages = [GatewayMessage(role="tool", tool_call_id="read", content=original)]
    fits = lambda _: True

    first = project(messages, [receipt], fits=fits, consumed_calls=set())
    later = project(messages, [receipt], fits=fits, consumed_calls={"read"})

    assert first == messages
    assert json.loads(later[0].content)["original_evidence"] == receipt
    assert messages[0].content == original


def test_replaced_content_cannot_use_an_old_receipt():
    original = "short exact bytes"
    receipt = {"reference": "receipt", "tool_call_id": "read", "document": {},
               "sha256": hashlib.sha256(original.encode()).hexdigest()}
    messages = [GatewayMessage(role="tool", tool_call_id="read", content="changed text")]

    assert project(messages, [receipt], consumed_calls={"read"}) == messages
