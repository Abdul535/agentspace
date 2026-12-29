"""What a task's grader (`tests/test.py`) imports (ADR-066 §5): the trial's API, its chat, and the reward it writes.

A grader reads state, never trusts the reply for what was done, and ends with `finish()`:

    g = Grade.from_env()
    g.check("saved", any("bakery" in m["content"].lower() for m in g.api.memories()))
    g.finish()
"""

import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agentspace.evals.api import EvalApi

# The variables the runner sets for a grader.
API_URL = "AGENTSPACE_EVAL_API_URL"
TOKEN = "AGENTSPACE_EVAL_TOKEN"
SESSION_ID = "AGENTSPACE_EVAL_SESSION_ID"
OUT = "AGENTSPACE_EVAL_OUT"
REWARD_FILE = "reward.json"


@dataclass
class Grade:
    """One step's grading: the checks so far and where `reward.json` goes."""

    api: EvalApi
    session_id: str
    out: Path
    checks: dict[str, int] = field(default_factory=dict)
    notes: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_env(cls) -> "Grade":
        """The grading of the step the runner started this script for; exits with a message when run by hand."""
        missing = [name for name in (API_URL, TOKEN, SESSION_ID, OUT) if not os.environ.get(name)]
        if missing:
            sys.exit(f"Run by the eval runner, not by hand (missing {', '.join(missing)}).")
        return cls(
            api=EvalApi(os.environ[API_URL], os.environ[TOKEN]),
            session_id=os.environ[SESSION_ID],
            out=Path(os.environ[OUT]),
        )

    def session(self) -> dict[str, Any]:
        """The chat: transcript, `running`, `awaiting_approval`, `approval_mode`."""
        return self.api.session(self.session_id)

    def reply(self) -> str:
        """The text of the agent's last reply in the chat ('' when it has none yet)."""
        return last_reply(self.session()["messages"])

    def said(self) -> str:
        """Every word the agent wrote in the chat, all replies joined (tool calls not included)."""
        return "\n".join(
            block["text"]
            for message in self.session()["messages"]
            if message.get("role") == "assistant"
            for block in message["content"]
            if block["type"] == "text"
        )

    def turns(self) -> list[dict[str, Any]]:
        """In a group (ADR-110), every turn its agents took, oldest first: `handle`, `outcome`, `text`, `tools`."""
        return [m for m in self.session()["messages"] if m.get("role") == "member_turn"]

    def tool_calls(self, name: str | None = None) -> list[dict[str, Any]]:
        """Every tool call the agent made in the chat (optionally only `name`'s), oldest first."""
        calls = [
            block
            for message in self.session()["messages"]
            if message.get("role") == "assistant"
            for block in message["content"]
            if block["type"] == "tool_call"
        ]
        return [call for call in calls if name is None or call["name"] == name]

    def ran(self, name: str) -> list[dict[str, Any]]:
        """The calls of tool `name` that ran and worked: not denied, timed out, waiting on the user or failed."""
        results = {
            message["tool_call_id"]: message
            for message in self.session()["messages"]
            if message.get("role") == "tool_result"
        }
        ran = []
        for call in self.tool_calls(name):
            result = results.get(call["id"])
            # A call the approval gate stopped carries `details.approval` with how it ended (ADR-039).
            approval = ((result or {}).get("details") or {}).get("approval") or {}
            if result is not None and not result["is_error"] and approval.get("outcome") not in ("deny", "timeout"):
                ran.append(call)
        return ran

    def waiting_approval(self) -> dict[str, Any] | None:
        """The tool call the run waits on the user for, or None."""
        return self.api.waiting_approval(self.session_id)

    def folder(self, path: str) -> list[str]:
        """The names in a workspace folder; empty when it doesn't exist."""
        return self.api.folder(self.session_id, path)

    def file(self, path: str) -> str | None:
        """A workspace file's text, or None when it doesn't exist."""
        return self.api.file(self.session_id, path)

    def check(self, name: str, passed: bool, note: str = "") -> bool:
        """Record one check as 1 or 0; `note` says what was seen, for the report when it fails."""
        self.checks[name] = 1 if passed else 0
        if note:
            self.notes[name] = note
        return passed

    def finish(self) -> None:
        """Write `reward.json` (every check, and `reward`: 1 only when all passed) and print each check."""
        if not self.checks:
            sys.exit("The grader made no checks: a step with nothing checked can't pass.")
        reward = {**self.checks, "reward": 1 if all(self.checks.values()) else 0}
        (self.out / REWARD_FILE).write_text(json.dumps(reward, indent=2) + "\n")
        for name, value in self.checks.items():
            note = f"  ({self.notes[name]})" if name in self.notes else ""
            print(f"{'pass' if value else 'FAIL'}  {name}{note}")
        self.api.close()


def last_reply(messages: list[dict[str, Any]]) -> str:
    """The text of the newest reply in a transcript, an agent's in a group too ('' when there is none)."""
    for message in reversed(messages):
        if message.get("role") == "member_turn" and message["outcome"] == "said":
            return message["text"]
        if message.get("role") == "assistant":
            return "".join(block["text"] for block in message["content"] if block["type"] == "text")
    return ""
