import { api } from "@/lib/api/client";
import type { components } from "@/lib/api/schema";

// The in-browser terminal's connection (ADR-062, ADR-080): a ticket over HTTP, then the shell's bytes over a WebSocket,
// which may land on any API server. Plain TypeScript, no React: `TerminalPanel` owns one and renders its `phase`.

type Schemas = components["schemas"];
type AwayStatus = Schemas["TerminalAway"]["status"];

// The subprotocol the server speaks; the ticket rides beside it, so it never appears in a URL or an access log.
const PROTOCOL = "agentspace.terminal.v1";
const TICKET_PREFIX = "agentspace.ticket.";
// A paste is sent in pieces at most this big (the server refuses frames over 64 KB).
const INPUT_CHUNK_BYTES = 16 * 1024;
// Waits between reconnect attempts after the connection drops; the last repeats until `MAX_RECONNECTS`.
const RECONNECT_DELAYS_MS = [400, 1000, 2000, 4000, 8000];
const MAX_RECONNECTS = 10;
// Remembers the open terminal per chat for this tab, so a reload or a trip to another chat picks it up again.
const STORAGE_PREFIX = "agentspace.terminal.";

// The server's close codes (api/terminal.py) and what each means here.
const CLOSE = {
  closed: 1000,
  restart: 1012,
  exited: 4000,
  badTicket: 4401,
  origin: 4403,
  gone: 4404,
  idle: 4408,
  superseded: 4409,
  away: 4410,
  atCap: 4429,
  failed: 4500,
  lost: 4502,
  moved: 4503,
} as const;

// What the panel says when a socket closes without the server's own `end` message (it was cut off first).
const FALLBACK: Record<number, { reason: string; message: string }> = {
  [CLOSE.closed]: { reason: "closed", message: "You closed the shell." },
  [CLOSE.restart]: { reason: "shutdown", message: "agentspace restarted, so the shell ended." },
  [CLOSE.exited]: { reason: "exited", message: "The shell exited." },
  [CLOSE.gone]: { reason: "gone", message: "That shell has ended. Start a new one." },
  [CLOSE.idle]: { reason: "idle", message: "Closed after a while without typing, so the computer can sleep." },
  [CLOSE.atCap]: {
    reason: "too_many_terminals",
    message: "You've hit the limit of open terminals. Close one in another chat or tab, then try again.",
  },
  [CLOSE.failed]: { reason: "failed", message: "The shell couldn't start. Try again." },
  [CLOSE.lost]: { reason: "lost", message: "The connection to this chat's computer dropped. It may have gone to sleep." },
  [CLOSE.origin]: { reason: "origin", message: "This page isn't allowed to open terminals." },
};

// Why a ticket was refused, in words, when the answer carries no message of its own (a proxy's page, an empty body).
function refusedFor(status: number): string {
  if (status === 401 || status === 403) return "You were signed out. Reload the page and sign in again.";
  if (status >= 500) return "agentspace couldn't open the terminal just now. Try again in a moment.";
  return "The terminal couldn't open. Try again; if it keeps failing, reload the page.";
}

/** Where the panel is: each phase is one designed state. */
export type TerminalPhase =
  | { kind: "preparing" } // asking for a ticket
  | { kind: "starting" } // the user asked to wake or start the computer; that takes a few seconds
  | { kind: "away"; status: AwayStatus; message: string } // asleep (Wake it), empty (Start it), off, or no_key (Add key)
  | { kind: "connecting" }
  | { kind: "open" }
  | { kind: "reconnecting"; attempt: number; inMs: number; offline: boolean }
  | { kind: "ended"; reason: string; message: string; canResume: boolean } // over; offer a new shell
  | { kind: "gone" } // the chat was deleted (or isn't the user's)
  | { kind: "error"; message: string };

/** What the connection needs from the terminal on screen. */
export type TerminalScreen = {
  write: (data: Uint8Array) => void;
  /** A dim line of our own between the shell's output, such as "some output was skipped". */
  note: (text: string) => void;
  /** Clears the screen before a new shell starts in it. */
  reset: () => void;
  size: () => { cols: number; rows: number };
};

type EndMessage = { type: "end"; reason: string; code: number | null; message: string };
type ServerMessage =
  | { type: "ready"; terminal_id: string; resumed: boolean }
  | { type: "skipped" }
  | EndMessage;

/** The browser's WebSocket URL for terminals: the API's own address when set (Vercel can't proxy sockets), else ours. */
export function terminalSocketUrl(): string {
  const direct = process.env.NEXT_PUBLIC_API_WS_URL;
  if (direct) return `${direct.replace(/\/$/, "")}/terminal/connect`;
  const scheme = window.location.protocol === "https:" ? "wss:" : "ws:";
  return `${scheme}//${window.location.host}/api/terminal/connect`;
}

// The sessionStorage key for one chat's open terminal.
function storageKey(sessionId: string): string {
  return STORAGE_PREFIX + sessionId;
}

// sessionStorage can throw (blocked storage); the terminal then just doesn't survive a reload.
function remembered(sessionId: string): string | null {
  try {
    return sessionStorage.getItem(storageKey(sessionId));
  } catch {
    return null;
  }
}

// Keeps (or forgets, with null) the chat's open terminal for this tab.
function remember(sessionId: string, terminalId: string | null): void {
  try {
    if (terminalId) sessionStorage.setItem(storageKey(sessionId), terminalId);
    else sessionStorage.removeItem(storageKey(sessionId));
  } catch {
    // Not remembered: a reload starts a new shell.
  }
}

/** One panel's terminal: asks for tickets, keeps the socket, reconnects after a blip, and reports its phase. */
export class TerminalConnection {
  phase: TerminalPhase = { kind: "preparing" };
  private socket: WebSocket | null = null;
  private terminalId: string | null;
  /** Output bytes received from this terminal so far; a reconnect asks for the rest. */
  private cursor = 0;
  private attempts = 0;
  private retriedTicket = false;
  private lastEnd: EndMessage | null = null;
  private timer: ReturnType<typeof setTimeout> | null = null;
  private disposed = false;
  /** Bumped on every new attempt, so a late answer to an older one is ignored. */
  private generation = 0;
  private readonly encoder = new TextEncoder();

  constructor(
    private readonly sessionId: string,
    private readonly screen: TerminalScreen,
    private readonly onPhase: (phase: TerminalPhase) => void,
  ) {
    this.terminalId = remembered(sessionId);
  }

  /** Connect: back to the terminal this tab had open in this chat, if any, else a new shell (never waking anything). */
  begin(): void {
    if (this.terminalId) void this.request({ resume: true });
    else void this.request({ start: false });
  }

  /** The user clicked Wake it / Start it: the server may now wake or create the computer. */
  startComputer(): void {
    void this.request({ start: true });
  }

  /** A fresh shell after the last one ended. */
  newShell(): void {
    this.forget();
    this.screen.reset();
    void this.request({ start: false });
  }

  /** Skip the wait and reconnect now. */
  retryNow(): void {
    this.clearTimer();
    if (this.terminalId) void this.request({ resume: true });
    else void this.request({ start: false });
  }

  /** Keystrokes and pastes from the terminal; dropped while not connected (the banner says so). */
  send(text: string): void {
    const socket = this.socket;
    if (!socket || socket.readyState !== WebSocket.OPEN || this.phase.kind !== "open") return;
    const bytes = this.encoder.encode(text);
    for (let start = 0; start < bytes.length; start += INPUT_CHUNK_BYTES) {
      socket.send(bytes.subarray(start, start + INPUT_CHUNK_BYTES));
    }
  }

  /** The terminal on screen changed size. */
  resize(cols: number, rows: number): void {
    if (this.socket?.readyState === WebSocket.OPEN && this.phase.kind === "open") {
      this.socket.send(JSON.stringify({ type: "resize", cols, rows }));
    }
  }

  /** The user ended the shell: the server kills it now instead of waiting for a reconnect. */
  end(): void {
    if (this.socket?.readyState === WebSocket.OPEN) this.socket.send(JSON.stringify({ type: "close" }));
    else {
      this.forget();
      this.setPhase({ kind: "ended", reason: "closed", message: "You closed the shell.", canResume: false });
    }
  }

  /** The panel unmounted: drop the socket without ending the shell, so coming back within a minute resumes it. */
  dispose(): void {
    this.disposed = true;
    this.clearTimer();
    this.generation++;
    this.socket?.close(1000);
    this.socket = null;
  }

  private setPhase(phase: TerminalPhase): void {
    if (this.disposed) return;
    this.phase = phase;
    this.onPhase(phase);
  }

  private forget(): void {
    this.terminalId = null;
    this.cursor = 0;
    remember(this.sessionId, null);
  }

  private clearTimer(): void {
    if (this.timer) clearTimeout(this.timer);
    this.timer = null;
  }

  // Ask for a ticket (resuming this terminal, or a new shell), then open the socket with it.
  private async request({ start = false, resume = false }: { start?: boolean; resume?: boolean }): Promise<void> {
    const generation = ++this.generation;
    this.socket?.close(1000);
    this.socket = null;
    if (!resume) this.setPhase(start ? { kind: "starting" } : { kind: "preparing" });
    else if (this.phase.kind !== "reconnecting") this.setPhase({ kind: "connecting" });
    const { cols, rows } = this.screen.size();
    const body =
      resume && this.terminalId
        ? { cols, rows, start: false, resume: { terminal_id: this.terminalId, cursor: this.cursor } }
        : { cols, rows, start };
    let result;
    try {
      result = await api.POST("/sessions/{session_id}/terminal", {
        params: { path: { session_id: this.sessionId } },
        body,
      });
    } catch {
      if (generation === this.generation) this.dropped();
      return;
    }
    if (generation !== this.generation || this.disposed) return;
    const { data, error, response } = result;
    if (response.status === 404) return this.setPhase({ kind: "gone" });
    if (error || !data) {
      const detail = (error as { detail?: unknown } | undefined)?.detail;
      const message =
        typeof detail === "string"
          ? detail
          : detail && typeof detail === "object" && "message" in detail
            ? String(detail.message)
            : refusedFor(response.status);
      // A 5xx while reconnecting is likely the server restarting: keep trying.
      if (resume && response.status >= 500) return this.dropped();
      return this.setPhase({ kind: "error", message });
    }
    if (data.status !== "ready") return this.setPhase({ kind: "away", status: data.status, message: data.message });
    this.connect(data.ticket, data.terminal_id, resume, generation);
  }

  private connect(ticket: string, terminalId: string, resume: boolean, generation: number): void {
    if (this.phase.kind !== "reconnecting") this.setPhase({ kind: "connecting" });
    this.lastEnd = null;
    let socket: WebSocket;
    try {
      socket = new WebSocket(terminalSocketUrl(), [PROTOCOL, TICKET_PREFIX + ticket]);
    } catch {
      return this.setPhase({ kind: "error", message: "The browser couldn't open a connection to the terminal." });
    }
    socket.binaryType = "arraybuffer";
    this.socket = socket;
    let opened = false;

    socket.onmessage = (event) => {
      if (generation !== this.generation) return;
      if (typeof event.data !== "string") {
        const bytes = new Uint8Array(event.data as ArrayBuffer);
        this.cursor += bytes.byteLength;
        this.screen.write(bytes);
        return;
      }
      let message: ServerMessage;
      try {
        message = JSON.parse(event.data) as ServerMessage;
      } catch {
        return;
      }
      if (message.type === "ready") {
        opened = true;
        this.attempts = 0;
        this.retriedTicket = false;
        if (!resume) {
          this.cursor = 0;
          this.screen.reset();
        }
        this.terminalId = message.terminal_id;
        remember(this.sessionId, terminalId);
        this.setPhase({ kind: "open" });
      } else if (message.type === "skipped") {
        this.screen.note("Some output was skipped: it came faster than it could be shown, or while you were away.");
      } else if (message.type === "end") {
        this.lastEnd = message;
      }
    };

    socket.onclose = (event) => {
      if (generation !== this.generation || this.disposed) return;
      this.socket = null;
      this.closed(event.code, opened || resume);
    };
  }

  // The socket closed: decide what the panel shows and whether to try again.
  private closed(code: number, wasOpen: boolean): void {
    const end = this.lastEnd;
    switch (code) {
      case CLOSE.badTicket:
        // An expired ticket (a slow network): one fresh one, then give up.
        if (!this.retriedTicket) {
          this.retriedTicket = true;
          return this.retryNow();
        }
        return this.setPhase({
          kind: "error",
          message: "The terminal couldn't confirm it's you. Reload the page, then try again.",
        });
      case CLOSE.away:
        // The computer fell asleep between the ticket and the socket: ask again, which shows Wake it.
        this.forget();
        return void this.request({ start: false });
      case CLOSE.superseded:
        // Another tab took this terminal; it stays theirs unless the user takes it back.
        return this.setPhase({
          kind: "ended",
          reason: "superseded",
          message: end?.message ?? "This terminal was opened in another tab.",
          canResume: true,
        });
      case CLOSE.moved:
        // The server that ran the shell stopped and left it running: reconnect, and the next one picks it up.
        return this.dropped();
      case CLOSE.restart:
        // A restarting server cuts its sockets before it can say what became of the shell: reconnect to find out
        // (a shell in a sandbox lives on; one on the server's own machine then says it ended).
        if (!end && wasOpen) return this.dropped();
        return this.ended(code, end);
      case CLOSE.closed:
      case CLOSE.exited:
      case CLOSE.gone:
      case CLOSE.idle:
      case CLOSE.atCap:
      case CLOSE.failed:
      case CLOSE.lost:
      case CLOSE.origin:
        return this.ended(code, end);
      default:
        // No word from the server (1006 and friends): a dropped connection.
        if (wasOpen) return this.dropped();
        return this.setPhase({
          kind: "error",
          message:
            "Couldn't reach the terminal. Check your connection and try again; if it keeps failing, tell whoever runs agentspace (their proxy may block WebSockets).",
        });
    }
  }

  // The shell is over: forget it and say how it ended, in the server's words when it sent them.
  private ended(code: number, end: EndMessage | null): void {
    this.forget();
    this.setPhase({
      kind: "ended",
      reason: end?.reason ?? FALLBACK[code].reason,
      message: end?.message ?? FALLBACK[code].message,
      canResume: false,
    });
  }

  // The connection dropped: wait (longer each time, and for the network to come back), then resume the terminal.
  private dropped(): void {
    if (this.attempts >= MAX_RECONNECTS) {
      return this.setPhase({ kind: "error", message: "Lost the connection to the terminal and couldn't get it back." });
    }
    const attempt = ++this.attempts;
    const inMs = RECONNECT_DELAYS_MS[Math.min(attempt - 1, RECONNECT_DELAYS_MS.length - 1)];
    const offline = typeof navigator !== "undefined" && navigator.onLine === false;
    this.setPhase({ kind: "reconnecting", attempt, inMs, offline });
    this.clearTimer();
    if (offline) {
      // Wait for the network instead of burning attempts on it.
      const back = () => {
        window.removeEventListener("online", back);
        if (!this.disposed && this.phase.kind === "reconnecting") this.retryNow();
      };
      window.addEventListener("online", back);
      return;
    }
    this.timer = setTimeout(() => this.retryNow(), inMs);
  }
}
