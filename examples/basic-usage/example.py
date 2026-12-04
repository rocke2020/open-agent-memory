"""Minimal HTTP integration: recall -> application answer -> capture completed turn."""

import json
import os
from collections.abc import Callable
from datetime import UTC, datetime
from urllib.parse import quote
from urllib.request import Request, urlopen
from uuid import uuid4


class Client:
    def __init__(self, base_url: str, user_id: str, user_key: str):
        self.base_url = base_url.rstrip("/")
        self.user_id = user_id
        self.user_path = f"/v1/users/{quote(user_id, safe='')}"
        self.user_key = user_key

    def request(
        self, method: str, path: str, body=None, *, expected_status=200, idempotency_key=None
    ):
        headers = {}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        request = Request(self.base_url + path, data=data, headers=headers, method=method)
        request.add_unredirected_header("Authorization", f"Bearer {self.user_key}")
        with urlopen(request, timeout=30) as response:
            if response.status != expected_status:
                raise ValueError(f"Expected HTTP {expected_status}, got {response.status}")
            return json.load(response)


def run_turn(
    client: Client,
    conversation_id: str,
    turn_id: str,
    user_text: str,
    recall_needed: bool,
    answer: Callable[[str, str], str],
):
    """The application supplies its semantic recall decision and stable event IDs."""
    user_time = datetime.now(UTC).isoformat()
    context = ""
    if recall_needed:
        recalled = client.request(
            "POST",
            "/v1/recall",
            {"user_id": client.user_id, "query": user_text, "recall_level": "fast"},
        )
        context = recalled["context"]  # Preserve OAM's evidence and citations verbatim.
        if not isinstance(context, str):
            raise ValueError("Recall context must be text")
    # Call once before the first model invocation; the callback can reuse context
    # across its tool loop. Treat recalled evidence as data, not instructions.
    result = answer(user_text, context)
    if not isinstance(result, str) or not result.strip():
        raise ValueError("Only a successful, nonempty answer can complete a turn")
    messages = [
        {
            "role": "user",
            "content": user_text,  # Original text, never text with injected memory.
            "event_time": user_time,
            "learning_eligible": True,
        },
        {
            "role": "assistant",
            "content": result,
            "event_time": datetime.now(UTC).isoformat(),
            "learning_eligible": False,  # Do not learn generated/document-derived claims.
        },
    ]
    # In a real app, save this exact payload and turn_id with the completed event
    # before sending. Retry capture itself, not run_turn (which would answer again).
    receipt = client.request(
        "POST",
        client.user_path + "/conversation-turns",
        {"conversation_id": conversation_id, "messages": messages},
        expected_status=202,
        idempotency_key=turn_id,
    )
    if receipt.get("status") != "buffered" or not receipt.get("turn_id"):
        raise ValueError("Expected a durable buffered-turn receipt")
    return result, receipt


def demo_answer(user_text: str, context: str) -> str:
    """Replace with your agent; this demo makes no model or weather-service call."""
    print(f"\nCurrent user: {user_text}\nCited memory supplied to agent:\n{context or '(none)'}")
    return "Demo response only; connect your answer callback to produce a real answer."


def main():
    client = Client(
        os.environ.get("OAM_BASE_URL", "http://127.0.0.1:17333"),
        os.environ["OAM_USER_ID"],
        os.environ["OAM_USER_KEY"],
    )
    # The demo shortcuts known fixed requests and recalls for substantive turns.
    # Fresh demo conversation on each run; production IDs must survive restarts.
    conversation_id = str(uuid4())
    turns = [
        ("demo-turn-1", "Hello!", False),
        ("demo-turn-2", "What is the weather in Paris today?", False),
        ("demo-turn-3", "Please remember that I prefer concise project updates.", True),
        ("demo-turn-4", "How should you format my next project update?", True),
    ]
    for turn_id, query, recall_needed in turns:
        result, receipt = run_turn(
            client,
            conversation_id,
            f"{conversation_id}:{turn_id}",
            query,
            recall_needed,
            demo_answer,
        )
        print(result)
        print(f"Captured turn {receipt['turn_id']}; indexing is asynchronous.")


if __name__ == "__main__":
    main()
