"use client";

import type { SessionCreate, SessionPublic } from "./client";
import { useArchiveSession, useCreateSession } from "./queries";
import { RateLimitedError } from "./rate-limit";
import { HttpError, type RunStreamItem } from "./stream";

/** What starts the new chat's first run, e.g. `streamPrompt` with the first message; its first event means queued. */
export type FirstRun = (sessionId: string, signal: AbortSignal) => AsyncGenerator<RunStreamItem>;

/**
 * Makes a chat only once there is something to run in it (ADR-097): creates it with `settings`, starts `first`, and
 * resolves once the server has queued that run, for the caller to open the chat, which attaches to it. Closing the
 * stream here never stops the run (ADR-007). A refusal (no key, a rate limit, a mention it can't resolve) means nothing
 * ran: the chat is archived so a retry doesn't leave an empty one in the sidebar, and the error is thrown for the
 * caller to show. A dropped connection leaves the chat alone: the run may have started there.
 */
export function useStartChat() {
  const create = useCreateSession();
  const archive = useArchiveSession();
  return async (settings: SessionCreate, first: FirstRun): Promise<SessionPublic> => {
    const session = await create.mutateAsync(settings);
    const abort = new AbortController();
    try {
      await first(session.id, abort.signal).next();
    } catch (error) {
      if (error instanceof HttpError || error instanceof RateLimitedError) archive.mutate(session.id);
      throw error;
    } finally {
      abort.abort();
    }
    return session;
  };
}
