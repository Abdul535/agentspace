import { authHeaders, onSessionEnded } from "@/lib/auth/browser";

import { type AgentEvent, errorMessage, type Mention, type RunSnapshot, statusMessage } from "./client";
import { rateLimitOf } from "./rate-limit";
import type { components } from "./schema";

type MessageCreate = components["schemas"]["MessageCreate"];

/** What the run streams carry: agent events, plus a snapshot first when attaching. */
export type RunStreamEvent = AgentEvent | RunSnapshot;

/** One streamed event and its SSE id, which resumes the stream right after it (ADR-028); null when it has none. */
export type RunStreamItem = { id: string | null; event: RunStreamEvent };

/** The server answered with an error status: retrying the same request won't help. */
export class HttpError extends Error {}

/**
 * Send a prompt (text, images or both) and yield the run's events as they stream in.
 *
 * The server owns the run (ADR-007): aborting `signal` only stops listening.
 * Stop the run itself with `POST /sessions/{id}/abort`.
 */
export async function* streamPrompt(
  sessionId: string,
  content: string,
  images: string[],
  signal: AbortSignal,
  mentions: Mention[] = [],
): AsyncGenerator<RunStreamItem> {
  // Images go as base64 data URLs; the server reads their type from the bytes and shrinks them (ADR-015).
  // Mentions go as what they point at; the server checks and resolves them before it queues the run (ADR-064).
  const body: MessageCreate = { content, images: images.map((data) => ({ data })), mentions };
  yield* readEvents(
    await fetch(`/api/sessions/${encodeURIComponent(sessionId)}/messages`, {
      method: "POST",
      headers: { ...(await authHeaders()), "content-type": "application/json", accept: "text/event-stream" },
      body: JSON.stringify(body),
      signal,
    }),
  );
}

/** Continue the transcript as it is, with no new message (a retry); streams like `streamPrompt`. */
export async function* streamContinue(sessionId: string, signal: AbortSignal): AsyncGenerator<RunStreamItem> {
  yield* readEvents(
    await fetch(`/api/sessions/${encodeURIComponent(sessionId)}/continue`, {
      method: "POST",
      headers: { ...(await authHeaders()), accept: "text/event-stream" },
      signal,
    }),
  );
}

/** Start one of the user's playbooks in this chat (ADR-057); streams like `streamPrompt`. */
export async function* streamPlaybook(
  sessionId: string,
  playbookId: string,
  inputs: Record<string, string>,
  signal: AbortSignal,
): AsyncGenerator<RunStreamItem> {
  yield* readEvents(
    await fetch(`/api/sessions/${encodeURIComponent(sessionId)}/playbook`, {
      method: "POST",
      headers: { ...(await authHeaders()), "content-type": "application/json", accept: "text/event-stream" },
      body: JSON.stringify({ playbook_id: playbookId, inputs }),
      signal,
    }),
  );
}

/** Resume the chat's stopped playbook from its failed or stopped step (ADR-057 §3); streams like `streamPrompt`. */
export async function* streamPlaybookResume(sessionId: string, signal: AbortSignal): AsyncGenerator<RunStreamItem> {
  yield* readEvents(
    await fetch(`/api/sessions/${encodeURIComponent(sessionId)}/playbook/resume`, {
      method: "POST",
      headers: { ...(await authHeaders()), accept: "text/event-stream" },
      signal,
    }),
  );
}

/** Summarize the older part of the transcript now (ADR-009); streams like `streamPrompt`. */
export async function* streamCompact(sessionId: string, signal: AbortSignal): AsyncGenerator<RunStreamItem> {
  yield* readEvents(
    await fetch(`/api/sessions/${encodeURIComponent(sessionId)}/compact`, {
      method: "POST",
      headers: { ...(await authHeaders()), accept: "text/event-stream" },
      signal,
    }),
  );
}

/** Put the files back to before a turn, later turns' changes included (ADR-050); streams like `streamPrompt`. */
export async function* streamUndo(sessionId: string, snapshotId: string, signal: AbortSignal): AsyncGenerator<RunStreamItem> {
  const path = `${encodeURIComponent(sessionId)}/snapshots/${encodeURIComponent(snapshotId)}/undo`;
  yield* readEvents(
    await fetch(`/api/sessions/${path}`, {
      method: "POST",
      headers: { ...(await authHeaders()), accept: "text/event-stream" },
      signal,
    }),
  );
}

/**
 * Attach to a session's run: a `run_snapshot` first, then live events until the run ends.
 *
 * With `lastEventId`, the server sends only the events after it instead of a snapshot,
 * or a snapshot if it can no longer replay them (ADR-028). `after` is the position of the newest message the chat
 * has loaded: a snapshot then carries only the messages after it (ADR-077).
 */
export async function* watchRun(
  sessionId: string,
  signal: AbortSignal,
  lastEventId?: string,
  after?: number,
): AsyncGenerator<RunStreamItem> {
  const query = after !== undefined && after >= 0 ? `?after=${after}` : "";
  yield* readEvents(
    await fetch(`/api/sessions/${encodeURIComponent(sessionId)}/events${query}`, {
      headers: {
        ...(await authHeaders()),
        accept: "text/event-stream",
        ...(lastEventId ? { "last-event-id": lastEventId } : {}),
      },
      signal,
    }),
  );
}

// Splits a fetch body into SSE events: EventSource can't POST, and fetch also lets us read error bodies.
async function* readEvents(response: Response): AsyncGenerator<RunStreamItem> {
  yield* readSse<RunStreamEvent>(response);
}

/**
 * Yield each SSE event of a fetch response, its `data` parsed as JSON into `T`; throws `HttpError` on an error status,
 * or `RateLimitedError` over a rate limit (ADR-085), for the caller to show the wait next to what was refused.
 */
export async function* readSse<T>(response: Response): AsyncGenerator<{ id: string | null; event: T }> {
  if (!response.ok || !response.body) {
    if (response.status === 401) onSessionEnded();
    const refusal = await rateLimitOf(response);
    if (refusal) throw refusal;
    const body = await response.json().catch(() => null);
    throw new HttpError(body ? errorMessage(body) : statusMessage(response.status));
  }

  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += value.replaceAll("\r\n", "\n");
    let end: number;
    while ((end = buffer.indexOf("\n\n")) !== -1) {
      const event = parseEvent<T>(buffer.slice(0, end));
      buffer = buffer.slice(end + 2);
      if (event) yield event;
    }
  }
}

// One SSE block's `data` lines, joined and parsed, with its `id`; null for a block with no data (a `: ping`).
function parseEvent<T>(block: string): { id: string | null; event: T } | null {
  const lines = block.split("\n");
  // The text after `field:`, minus the one optional space the SSE format allows.
  const values = (field: string) =>
    lines.filter((line) => line.startsWith(`${field}:`)).map((line) => line.slice(field.length + 1).replace(/^ /, ""));
  const data = values("data").join("\n");
  return data ? { id: values("id").at(-1) ?? null, event: JSON.parse(data) as T } : null;
}
