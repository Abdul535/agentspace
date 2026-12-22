"""Writes a long transcript straight into a chat's rows, for the `long-chat` scenario (scaling item #5).

Saving thousands of messages through the API would take a run for every prompt, so the scenario makes the chat
through the API and then adds its transcript here, in the shapes the app saves.
"""

import base64
import io
import json
import random
import secrets
from collections.abc import Iterator
from typing import Any

import asyncpg
from PIL import Image
from sqlalchemy import make_url

from agentspace.session.store import message_adapter

UNIT = 4
"""Messages in one exchange: a prompt, a reply calling a tool, the tool's result and the answer."""
IMAGE_SIDE = 290
"""Pixels per side of the seeded picture: noise, which PNG can't shrink, so it is about 250 KB like a screenshot."""
INSERT = """
INSERT INTO messages (id, session_id, parent_id, seq, role, data, created_at)
VALUES ($1, $2, $3, $4, $5, $6::jsonb, now())
"""


async def seed_transcript(database_url: str, session_id: str, *, messages: int, images: int) -> None:
    """Append `messages` messages to an empty chat, the last `images` prompts' worth spread evenly with a picture.

    The pictures are inline base64 in the prompt (ADR-015), as every chat saved them before images had a table of
    their own: the shape the chats people already have keep.
    """
    url = make_url(database_url).set(drivername="postgresql").render_as_string(hide_password=False)
    connection = await asyncpg.connect(url, timeout=10)
    try:
        rows = list(transcript(session_id, messages=messages, images=images))
        await connection.executemany(INSERT, rows)
    finally:
        await connection.close()


def transcript(session_id: str, *, messages: int, images: int) -> Iterator[tuple[Any, ...]]:
    """The rows to insert, oldest first, each pointing at the one before it as the app's rows do."""
    exchanges = -(-messages // UNIT)  # TS: Math.ceil(messages / UNIT)
    every = max(1, exchanges // images) if images else 0
    picture = noise_png() if images else ""
    parent: str | None = None
    for seq in range(messages):
        exchange, step = divmod(seq, UNIT)
        # Counted back from the newest exchange, so the newest page shows a picture, as a recent screenshot would.
        back = exchanges - 1 - exchange
        pictured = every > 0 and back % every == 0 and back // every < images
        data = message(exchange, step, picture if pictured else None)
        row_id = secrets.token_hex(8)
        yield (row_id, session_id, parent, seq, data["role"], json.dumps(data))
        parent = row_id


def message(exchange: int, step: int, picture: str | None) -> dict[str, Any]:
    """Message `step` of exchange `exchange`, checked against the app's message models."""
    words = random.Random(exchange).choices(WORDS, k=200)  # the same chat for the same sizes
    call_id = f"call_{exchange}"
    match step:  # TS: like a switch on the value
        case 0:
            text = f"Question {exchange}: " + " ".join(words[:30])
            content: Any = [{"type": "text", "text": text}, image(picture)] if picture else text
            data: dict[str, Any] = {"role": "user", "content": content, "timestamp": stamp(exchange)}
        case 1:
            call = {"type": "tool_call", "id": call_id, "name": "read", "arguments": {"path": f"notes/{exchange}.md"}}
            data = reply([{"type": "text", "text": "Let me read the notes."}, call], "tool_use", exchange)
        case 2:
            result = {"type": "text", "text": " ".join(words) * 2}
            data = {
                "role": "tool_result",
                "tool_call_id": call_id,
                "tool_name": "read",
                "content": [result],
                "timestamp": stamp(exchange),
            }
        case _:
            data = reply([{"type": "text", "text": " ".join(words[:120])}], "stop", exchange)
    # TS: like Schema.parse(data): a shape the app can't read would make the measurement meaningless.
    message_adapter.validate_python(data)
    return data


def reply(content: list[dict[str, Any]], stop_reason: str, exchange: int) -> dict[str, Any]:
    """An assistant reply with a cost, as a model's would be saved."""
    usage = {"input": 2000, "output": 200, "total": 2200, "cost": {"input": 0.002, "output": 0.001, "total": 0.003}}
    return {
        "role": "assistant",
        "content": content,
        "provider": "openrouter",
        "model": "loadtest/fake",
        "usage": usage,
        "stop_reason": stop_reason,
        "timestamp": stamp(exchange),
    }


def image(picture: str) -> dict[str, Any]:
    """A pasted picture's block, inline."""
    return {"type": "image", "data": picture, "mime_type": "image/png"}


def stamp(exchange: int) -> int:
    """A Unix-milliseconds time a minute per exchange after a fixed start, so the chat reads in order."""
    return 1_760_000_000_000 + exchange * 60_000


def noise_png() -> str:
    """Base64 of a PNG of random pixels, about 250 KB."""
    pixels = random.Random(0).randbytes(IMAGE_SIDE * IMAGE_SIDE * 3)
    out = io.BytesIO()
    Image.frombytes("RGB", (IMAGE_SIDE, IMAGE_SIDE), pixels).save(out, format="PNG")
    return base64.b64encode(out.getvalue()).decode()


WORDS = (
    "agent tool model prompt reply stream chat image page message window summary context token cost run worker "
    "server database index query cache branch file note plan step result error retry limit scale order list"
).split()
