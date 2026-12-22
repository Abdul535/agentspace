// Big transfers (ADR-086): workspace files, shown files and exports. A server sends only so many at once; past that it
// answers 503 `busy` with when to ask again, which these requests wait out on their own a few times. A body that
// stops early (a dropped connection, a file that failed midway) says so, instead of the browser's "network error".

/** What a transfer says once the server stayed busy through every retry. */
export const BUSY = "The server is busy sending other files. Try again in a few seconds.";
/** What a transfer says when its body stopped before the end. */
export const CUT_OFF = "The download was cut off before it finished. Try again.";
/** How many times a busy refusal is asked again on its own before the user is told. */
export const BUSY_RETRIES = 3;

/** A transfer the server refused while it sends as many as it can; asking again after `retryAt` may work. */
export class ServerBusyError extends Error {
  constructor(readonly retryAt: number) {
    super(BUSY);
    this.name = "ServerBusyError";
  }
}

/** A transfer whose body stopped before its end. */
export class CutOffError extends Error {
  constructor() {
    super(CUT_OFF);
    this.name = "CutOffError";
  }
}

/** The refusal in a 503 `busy` answer, as a `ServerBusyError`; null for any other answer. Reads a copy of the body. */
export async function busyOf(response: Response): Promise<ServerBusyError | null> {
  if (response.status !== 503) return null;
  const body: unknown = await response
    .clone()
    .json()
    .catch(() => null);
  const detail = body && typeof body === "object" && "detail" in body ? body.detail : null;
  if (!detail || typeof detail !== "object" || !("code" in detail) || detail.code !== "busy") return null;
  // The header, as any HTTP client reads it; the body's copy when a proxy dropped it.
  const header = Number(response.headers.get("retry-after"));
  const copy = "retry_after" in detail ? Number(detail.retry_after) : NaN;
  const seconds = header > 0 ? header : copy > 0 ? copy : 3;
  return new ServerBusyError(Date.now() + seconds * 1000);
}

/** How long to wait before asking again after `error`: as long as the server said; null when it isn't a busy refusal. */
export function busyWait(error: unknown): number | null {
  if (!(error instanceof ServerBusyError)) return null;
  // A little spread, so the transfers one busy spell refused don't all come back in the same instant.
  return Math.max(0, error.retryAt - Date.now()) + Math.random() * 1000;
}

/** Retries for a transfer a click starts (a mutation): a busy refusal is asked again after its wait, nothing else. */
export const BUSY_RETRY = {
  retry: (failures: number, error: Error) => error instanceof ServerBusyError && failures < BUSY_RETRIES,
  retryDelay: (_failures: number, error: Error) => busyWait(error) ?? 0,
};

/** The busy refusal a transfer is waiting out before its next try, or null; for its cue. */
export function waitingOn(pending: boolean, failure: Error | null): ServerBusyError | null {
  return pending && failure instanceof ServerBusyError ? failure : null;
}

/** A transfer's request, with a body cut short thrown as `CutOffError` rather than the browser's own words. */
export async function transfer<T>(request: Promise<T>): Promise<T> {
  try {
    return await request;
  } catch (error) {
    // fetch failing outright is already a plain Error (`UNREACHABLE`, client.ts): a TypeError left is the body's read.
    if (error instanceof TypeError) throw new CutOffError();
    throw error;
  }
}
