"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useRouter } from "next/navigation";
import { useSyncExternalStore } from "react";

import type { SessionCreate, SessionPublic, UserMessage } from "./client";
import { sessionQuery, useArchiveSession, useCreateSession } from "./queries";
import { RateLimitedError } from "./rate-limit";
import { HttpError, type RunStreamItem } from "./stream";
import { seedFirstPrompt } from "./transcript";

/** What starts the new chat's first run, e.g. `streamPrompt` with the first message; its first event means queued. */
export type FirstRun = (sessionId: string, signal: AbortSignal) => AsyncGenerator<RunStreamItem>;

/**
 * Makes a chat only once there is something to run in it (ADR-097): creates it with `settings`, starts `first`, and
 * opens the chat once the server has queued that run; the chat attaches to it. Closing the stream here never stops the
 * run (ADR-007). A refusal (no key, a rate limit, a mention it can't resolve) means nothing ran: the chat is archived
 * so a retry doesn't leave an empty one in the sidebar, and the error is thrown for the caller to show. A dropped
 * connection leaves the chat alone: the run may have started there.
 *
 * The chat opens without a blank or a skeleton (ADR-103): its page is prefetched while the run is queued, its details
 * start loading before it opens, and `prompt` (the first message as typed, when there is one) shows at once.
 */
export function useStartChat() {
  const router = useRouter();
  const queryClient = useQueryClient();
  const create = useCreateSession();
  const archive = useArchiveSession();
  return async (settings: SessionCreate, first: FirstRun, prompt?: UserMessage): Promise<SessionPublic> => {
    const session = await create.mutateAsync(settings);
    const href = `/sessions/${session.id}`;
    // The page only needs the chat's id, which is known now: fetched while the run is queued, it opens with no wait.
    router.prefetch(href, { kind: "full" });
    const abort = new AbortController();
    try {
      await first(session.id, abort.signal).next();
    } catch (error) {
      if (error instanceof HttpError || error instanceof RateLimitedError) archive.mutate(session.id);
      throw error;
    } finally {
      abort.abort();
    }
    // Only now: fetched before the run is queued, the chat would say it isn't running and never attach to it.
    void queryClient.prefetchQuery(sessionQuery(queryClient, session.id));
    if (prompt) {
      seedFirstPrompt(queryClient, session.id, prompt);
      setOpening(prompt);
    }
    router.push(href);
    return session;
  };
}

// The first prompt of the chat being opened, for its page's placeholder until the chat draws itself (`chatOpened`).
// A module-level store, since the placeholder renders where no props from the home page reach.
let opening: UserMessage | null = null;
const listeners = new Set<() => void>();

function setOpening(prompt: UserMessage | null) {
  opening = prompt;
  for (const listener of listeners) listener();
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/** The first prompt of the chat opening right now, shown by its page's placeholder; null when none is. */
export function useOpeningPrompt(): UserMessage | null {
  // Null on the server: the placeholder in the prerendered shell never has one.
  return useSyncExternalStore(subscribe, () => opening, () => null);
}

/** Called by a chat once it draws itself: its own transcript shows the prompt from then on. */
export function chatOpened() {
  if (opening) setOpening(null);
}
