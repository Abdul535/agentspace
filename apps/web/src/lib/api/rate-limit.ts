import { useSyncExternalStore } from "react";

// Requests the API refused over a rate limit (ADR-085): the error they throw, the notice's list of them, and the waits
// that retries and polls take instead of asking again at once.

// What a refusal says where it stays on screen as it was (an error under a button): a count there would go stale, so
// the count lives in the notice and the chat, which tick.
export const RATE_LIMITED = "Too many requests: wait a few seconds, then try again.";

/** A request the API refused over a rate limit; asking again before `retryAt` (a `Date.now()` time) is refused too. */
export class RateLimitedError extends Error {
  constructor(
    readonly retryAt: number,
    readonly budget: string,
  ) {
    super(RATE_LIMITED);
    this.name = "RateLimitedError";
  }
}

/**
 * The refusal in a 429 answer, as a `RateLimitedError`; null for any other answer, the run cap's own 429 included.
 * Reads a copy of the body, so the answer can still be read after.
 */
export async function rateLimitOf(response: Response): Promise<RateLimitedError | null> {
  if (response.status !== 429) return null;
  const body: unknown = await response
    .clone()
    .json()
    .catch(() => null);
  const detail = body && typeof body === "object" && "detail" in body ? body.detail : null;
  if (!detail || typeof detail !== "object" || !("code" in detail) || detail.code !== "rate_limited") return null;
  // The header, as any HTTP client reads it; the body's copy when a proxy dropped it.
  const header = Number(response.headers.get("retry-after"));
  const copy = "retry_after" in detail ? Number(detail.retry_after) : NaN;
  const seconds = header > 0 ? header : copy > 0 ? copy : 1;
  const budget = "budget" in detail && typeof detail.budget === "string" ? detail.budget : "cheap";
  return new RateLimitedError(Date.now() + seconds * 1000, budget);
}

/** How long a retry or a poll should wait after `error`: until its budget is back; null when it isn't a refusal. */
export function rateLimitWait(error: unknown): number | null {
  if (!(error instanceof RateLimitedError)) return null;
  // A little spread, so the requests a refusal held back don't all ask again in the same instant.
  return Math.max(0, error.retryAt - Date.now()) + Math.random() * 500;
}

/** A poll's interval: `ms`, or longer while its last answer was a refusal whose budget isn't back yet. */
export function pollAfter(error: unknown, ms: number): number {
  return Math.max(ms, rateLimitWait(error) ?? 0);
}

// The refusals the notice shows, one a budget (the newest), and who to tell when they change.
let refusals: readonly RateLimitedError[] = [];
const listeners = new Set<() => void>();
const NONE: readonly RateLimitedError[] = [];

function changed(next: readonly RateLimitedError[]) {
  refusals = next;
  for (const listener of listeners) listener();
}

/** Show `refusal` in the notice, in place of an earlier one of its budget. */
export function noteRateLimit(refusal: RateLimitedError) {
  changed([...refusals.filter((r) => r.budget !== refusal.budget), refusal]);
}

/** Take every refusal out of the notice: dismissed, or every wait is over. */
export function clearRateLimits() {
  if (refusals.length > 0) changed(NONE);
}

/** The refusals the notice shows, newest last; re-renders when one comes or they are cleared. */
export function useRateLimits(): readonly RateLimitedError[] {
  return useSyncExternalStore(
    (listener) => {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    () => refusals,
    () => NONE,
  );
}
