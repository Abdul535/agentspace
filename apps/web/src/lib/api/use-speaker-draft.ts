"use client";

import { useEffect, useState } from "react";

import { HttpError, type RunStreamEvent, watchRun } from "./stream";

/** What the group member speaking now is writing. */
export type SpeakerDraft = {
  /** The words of its reply so far; null while it isn't writing any. */
  text: string | null;
  /** The group's computer is being started or woken, so its first tool call waits (ADR-035). */
  starting: boolean;
};

const NOTHING: SpeakerDraft = { text: null, starting: false };
// Tries to reopen a dropped stream, one a second. After that the words are missed, never the reply: the group's own
// stream brings it whole.
const MAX_RETRIES = 5;

// Applies one event of the member's own run.
function reduce(draft: SpeakerDraft, event: RunStreamEvent): SpeakerDraft {
  switch (event.type) {
    case "run_snapshot": {
      if (!event.streaming) return draft;
      const text = event.streaming.content.flatMap((block) => (block.type === "text" ? [block.text] : [])).join("");
      return { ...draft, text };
    }
    case "message_start":
      return event.message.role === "assistant" ? { ...draft, text: "" } : draft;
    case "message_update":
      if (event.event.type !== "text_delta") return draft;
      return { ...draft, text: (draft.text ?? "") + event.event.delta };
    // What it wrote before calling a tool was a step on the way, not its reply; a failed try starts over.
    case "tool_execution_start":
    case "auto_retry_start":
      return { ...draft, text: null };
    case "workspace_status":
      return { ...draft, starting: event.status === "starting" };
    // The finished text stays until the group has the reply, so the card never empties in between.
    default:
      return draft;
  }
}

/**
 * The words a group member is writing (ADR-110 §6), from its own chat's stream: the group's says only what it does.
 * Mount it for one turn (key by the member and round), so each turn starts empty.
 */
export function useSpeakerDraft(sessionId: string): SpeakerDraft {
  const [draft, setDraft] = useState<SpeakerDraft>(NOTHING);

  // An effect, not a query: it subscribes to a stream rather than fetching data.
  useEffect(() => {
    const abort = new AbortController();
    async function follow() {
      let lastId: string | undefined;
      for (let tries = 0; tries <= MAX_RETRIES && !abort.signal.aborted; tries++) {
        try {
          for await (const { id, event } of watchRun(sessionId, abort.signal, lastId)) {
            if (id) lastId = id;
            setDraft((current) => reduce(current, event));
            if (event.type === "agent_end" || (event.type === "run_snapshot" && !event.running)) return;
          }
        } catch (error) {
          if (error instanceof HttpError) return;
        }
        await new Promise((resolve) => setTimeout(resolve, 1000));
      }
    }
    void follow();
    return () => abort.abort();
  }, [sessionId]);

  return draft;
}
