"""A trial's view of the eval API, as one signed-in user: what the runner and the graders read and do through it."""

import json
from collections.abc import Sequence
from typing import Any

import httpx

from agentspace.agent.approval import Decision

TIMEOUT = httpx.Timeout(30, connect=5)
"""Every call but a run's stream answers fast; a hung server fails the trial instead of hanging the runner."""


TRANSCRIPT_PAGE = 100
"""Messages per page when reading a transcript: the most `GET /sessions/{id}/messages` sends at once."""


class EvalApiError(Exception):
    """The API refused or failed a call: its method, path, status and body, for the trial's error."""

    def __init__(self, message: str, status: int | None = None, code: str | None = None) -> None:
        """`status`: the HTTP status, None when no answer came; `code`: the API's refusal code, if it gave one."""
        super().__init__(message)
        self.status = status
        self.code = code


def _refused(method: str, path: str, response: httpx.Response) -> EvalApiError:
    """The error for a non-2xx answer (its body must have been read), with the refusal code of a `refusal()` body."""
    try:
        detail = response.json().get("detail")
    except ValueError:
        detail = None
    code = detail.get("code") if isinstance(detail, dict) else None
    message = f"{method} {path}: {response.status_code} {response.text[:500]}"
    return EvalApiError(message, response.status_code, code)


class EvalApi:
    """The routes a trial uses, called as its user. Raises `EvalApiError` on any non-2xx answer."""

    def __init__(self, base_url: str, token: str, client: httpx.Client | None = None) -> None:
        """Calls `base_url` with `token`; tests pass their own `client`."""
        self._http = client or httpx.Client(base_url=base_url, timeout=TIMEOUT)
        self._headers = {"Authorization": f"Bearer {token}"}

    def close(self) -> None:
        """Close the connection pool."""
        self._http.close()

    def call(self, method: str, path: str, body: Any = None, params: dict[str, str] | None = None) -> httpx.Response:
        """One request; the response when it succeeded, else `EvalApiError` with what the API said."""
        try:
            response = self._http.request(method, path, json=body, params=params, headers=self._headers)
        except httpx.HTTPError as exc:
            raise EvalApiError(f"{method} {path}: {type(exc).__name__}: {exc}") from exc
        if response.is_error:
            raise _refused(method, path, response)
        return response

    def save_key(self, provider: str, api_key: str) -> None:
        """Save the user's model key (ADR-026); the API checks it with the provider first."""
        self.call("PUT", f"/provider-keys/{provider}", {"api_key": api_key})

    def create_session(self, model: str, title: str) -> str:
        """A new chat with the default agent on `model`; its id."""
        return self.call("POST", "/sessions", {"model": model, "title": title}).json()["id"]

    def create_agent(self, name: str, description: str, instructions: str, model: str, tools: Sequence[str]) -> str:
        """Save an agent of the user's (ADR-059); its id."""
        body = {
            "name": name,
            "description": description,
            "instructions": instructions,
            "model": model,
            "tools": list(tools),
        }
        return self.call("POST", "/agents", body).json()["id"]

    def create_group(self, agent_ids: Sequence[str], name: str) -> str:
        """A new group of these agents (ADR-110), who speak in this order; its id, which works as a chat's does."""
        return self.call("POST", "/groups", {"agent_ids": list(agent_ids), "name": name}).json()["id"]

    def set_approval_mode(self, session_id: str, mode: str) -> None:
        """Ask first (`ask`) or run every tool without asking (`full`), as the message box's control does."""
        self.call("PATCH", f"/sessions/{session_id}", {"approval_mode": mode})

    def session(self, session_id: str) -> dict[str, Any]:
        """The chat with `running` and `awaiting_approval`, and its whole transcript as `messages`."""
        detail = self.call("GET", f"/sessions/{session_id}").json()
        return {**detail, "messages": self.transcript(session_id)}  # TS: { ...detail, messages: ... }

    def transcript(self, session_id: str) -> list[dict[str, Any]]:
        """Every message of the chat, oldest first, read a page at a time as the web app reads it (ADR-077)."""
        messages: list[dict[str, Any]] = []
        params = {"limit": str(TRANSCRIPT_PAGE)}
        while True:
            page = self.call("GET", f"/sessions/{session_id}/messages", params=params).json()
            # A page is newest first: the older page goes in front of what was read so far.
            messages[:0] = [entry["message"] for entry in reversed(page)]
            if len(page) < TRANSCRIPT_PAGE:
                return messages
            params = {"limit": str(TRANSCRIPT_PAGE), "before": str(page[-1]["seq"])}

    def send(self, session_id: str, content: str) -> None:
        """Queue a run on a new message. Returns once it is queued: the server owns the run, not this connection."""
        path = f"/sessions/{session_id}/messages"
        try:
            # The answer is the run's event stream; a 2xx means the run is queued, so stop listening right away.
            with self._http.stream("POST", path, json={"content": content}, headers=self._headers) as response:
                if response.is_error:
                    response.read()
                    raise _refused("POST", path, response)
        except httpx.HTTPError as exc:
            raise EvalApiError(f"POST {path}: {type(exc).__name__}: {exc}") from exc

    def waiting_approval(self, session_id: str) -> dict[str, Any] | None:
        """The tool call the run waits on the user for (`tool_call_id`, `tool_name`, `arguments`), or None."""
        path = f"/sessions/{session_id}/events"
        try:
            # The stream's first event is a snapshot of the run, which names the call waiting for an answer.
            with self._http.stream("GET", path, headers=self._headers) as response:
                if response.is_error:
                    response.read()
                    raise _refused("GET", path, response)
                for line in response.iter_lines():
                    if line.startswith("data:"):
                        return json.loads(line[len("data:") :]).get("approval")
        except httpx.HTTPError as exc:
            raise EvalApiError(f"GET {path}: {type(exc).__name__}: {exc}") from exc
        return None

    def answer(self, session_id: str, tool_call_id: str, decision: Decision) -> None:
        """Allow (`once`) or deny the waiting tool call, as the chat's approval card does."""
        self.call("POST", f"/sessions/{session_id}/approvals/{tool_call_id}", {"decision": decision})

    def running_tasks(self, session_id: str) -> int:
        """How many of the chat's background tasks (ADR-055) are still running."""
        tasks = self.call("GET", f"/sessions/{session_id}/tasks").json()
        return sum(1 for task in tasks if task["status"] == "running")

    def abort(self, session_id: str) -> None:
        """Stop the chat's run and tasks; nothing running is fine."""
        try:
            self.call("POST", f"/sessions/{session_id}/abort")
        except EvalApiError as exc:
            if exc.status != 409:
                raise

    def create_skill(self, name: str, description: str, body: str) -> None:
        """Save one of the user's own skills (ADR-069)."""
        self.call("POST", "/skills", {"name": name, "description": description, "body": body})

    def set_memory(self, content: str, replaces: str | None = None) -> None:
        """Save a memory about the user, or rewrite the one reading `replaces`, as on the Memory page (ADR-065 §6)."""
        if replaces is None:
            self.call("POST", "/memories", {"scope": "user", "content": content})
            return
        # TS: next(...) is like Array.find; the None default makes "not found" a value, not an exception.
        memory = next((m for m in self.memories() if m["content"] == replaces), None)
        if memory is None:
            raise EvalApiError(f"no memory reads {replaces!r} to edit", 404)
        self.call("PATCH", f"/memories/{memory['id']}", {"version": memory["version"], "content": content})

    def memories(self) -> list[dict[str, Any]]:
        """The user's memories (ADR-065), newest edit first."""
        return self.call("GET", "/memories").json()["memories"]

    def add_todo_server(self) -> None:
        """Add the to-do MCP server (ADR-107), as on the MCP page."""
        self.call("POST", "/mcp-servers/todo")

    def todos(self) -> list[dict[str, Any]]:
        """The user's saved to-dos (`title`, `done`), oldest first."""
        return self.call("GET", "/quicktest/todos").json()

    def connected_apps(self) -> list[str]:
        """The slugs of the apps the user has signed in to through Composio (ADR-068); [] when it isn't set up."""
        page = self.call("GET", "/composio/apps", params={"connected": "true"}).json()
        return [app["slug"] for app in page["apps"] if app["connected"]]

    def folder(self, session_id: str, path: str) -> list[str]:
        """The names in a workspace folder; empty when it doesn't exist (also when the workspace has no files)."""
        try:
            listing = self.call("GET", f"/sessions/{session_id}/files", params={"path": path}).json()
        except EvalApiError as exc:
            if exc.status == 404:
                return []
            raise
        # A workspace that was never written to answers `{"status": "empty"}`, with no entries.
        if listing.get("status") == "empty":
            return []
        if "entries" not in listing:
            raise EvalApiError(f"GET /sessions/{session_id}/files: the workspace is {listing.get('status')}.")
        return [entry["name"] for entry in listing["entries"]]

    def file(self, session_id: str, path: str) -> str | None:
        """A workspace file's text, or None when it doesn't exist (also when the workspace has no files at all)."""
        try:
            return self.call("GET", f"/sessions/{session_id}/files/content", params={"path": path}).text
        except EvalApiError as exc:
            # 409 `empty`: the chat never wrote a file, so its workspace doesn't exist yet. Other 409s (a sleeping
            # sandbox) are real errors: the file may be there.
            if exc.status == 404 or (exc.status == 409 and exc.code == "empty"):
                return None
            raise
