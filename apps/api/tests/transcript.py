"""Reads a chat's transcript through the API, a page at a time, as the web app does (ADR-077)."""

from typing import Any

from fastapi.testclient import TestClient

PAGE = 100
"""The most messages `GET /sessions/{id}/messages` sends at once."""


def transcript(client: TestClient, session_id: str, **kwargs: Any) -> list[dict[str, Any]]:
    """Every message of the chat, oldest first; `kwargs` go with each request, such as `headers`."""
    messages: list[dict[str, Any]] = []
    params: dict[str, int] = {"limit": PAGE}
    while True:
        response = client.get(f"/sessions/{session_id}/messages", params=params, **kwargs)
        assert response.status_code == 200, response.text
        page = response.json()
        # A page is newest first: the older page goes in front of what was read so far.
        messages[:0] = [entry["message"] for entry in reversed(page)]
        if len(page) < PAGE:
            return messages
        params = {"limit": PAGE, "before": page[-1]["seq"]}
