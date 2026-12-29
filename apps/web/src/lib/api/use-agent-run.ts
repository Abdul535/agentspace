"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";

import {
  type ApprovalDecision,
  type ApprovalEnd,
  type ApprovalRequest,
  api,
  type AutoRetry,
  type ContextFileNote,
  errorMessage,
  type Mention,
  type Speaking,
  UNREACHABLE,
  type UserMessage,
} from "./client";
import { imagesOf, textOf, typedPrompt } from "./content";
import { mayHaveWritten, refreshFiles } from "./files";
import { primeImages } from "./images";
import { queryKeys } from "./queries";
import { RateLimitedError } from "./rate-limit";
import {
  HttpError,
  type RunStreamEvent,
  type RunStreamItem,
  streamCompact,
  streamContinue,
  streamPlaybook,
  streamPlaybookResume,
  streamPrompt,
  streamUndo,
  watchRun,
} from "./stream";
import { type LiveMessage, type RunBase, refreshTranscript, transcriptEnd } from "./transcript";

/** The `details` of a tool's live update, as the tool sent them. */
export type ToolDetails = Record<string, unknown>;

/** Where a message typed during a run goes: after the current turn, or once the run would stop. */
export type QueueKind = "steer" | "follow_up";

/** A message queued on the running agent that it hasn't picked up yet. */
export type QueuedMessage = { kind: QueueKind; content: string };

type RunState = {
  running: boolean;
  /** The messages a `run_snapshot` gave when attaching, those the loaded transcript lacked; shown after it until the
   * run ends and the transcript has them (ADR-077). */
  base: RunBase | null;
  /** Messages finished during this run, with their places, shown until the refreshed transcript has them. */
  messages: LiveMessage[];
  /** The prompt just sent, shown at once; null once the server sends back its saved copy or refuses it. */
  sent: UserMessage | null;
  /** Text of the assistant message being streamed; null when none is streaming. */
  draft: string | null;
  /** Reasoning of the assistant message being streamed, which arrives before its text (ADR-012); null when none. */
  draftThinking: string | null;
  /** Tool calls currently executing, by call id. */
  pendingTools: Set<string>;
  /** Latest live output of running tool calls (e.g. bash so far), by call id. Each update replaces the last. */
  toolOutput: Map<string, string>;
  /** The facts behind that output, by call id: a subagent's progress (ADR-052). Each update replaces the last. */
  toolDetails: Map<string, ToolDetails>;
  /** The group member speaking now (ADR-110); null between turns, and in any other chat. */
  speaking: Speaking | null;
  /** The run is summarizing older messages (ADR-009). */
  compacting: boolean;
  /** The session's sandbox is being created or woken, so the first tool call waits (ADR-035). */
  workspaceStarting: boolean;
  /** The run waits in the queue for a free worker; its `agent_start` ends the wait (ADR-037). */
  waitingForWorker: boolean;
  /** The workspace's AGENTS.md / CLAUDE.md this run followed, cut or skipped (ADR-041); empty when it has none. */
  contextFiles: ContextFileNote[];
  /** The tool call waiting for the user to allow or deny it (ADR-039); null when none is. */
  approval: ApprovalRequest | null;
  /** How each question this run asked was settled, by call id, so its tool call can say so. */
  approvalOutcomes: Map<string, ApprovalEnd>;
  /** The run is an undo this tab started, putting a turn's files back (ADR-050). */
  undoing: boolean;
  /** The stream dropped mid-run and is being reopened after the last event seen (ADR-028). */
  reconnecting: boolean;
  /** The reply failed for a passing reason and is being tried again (ADR-049); null when it isn't. */
  retry: AutoRetry | null;
  /** Stop was pressed and the run hasn't ended yet; its `agent_end` clears it. */
  stopping: boolean;
  /** Reopening a dropped stream gave up while the run may still be going: `reattach` tries again. */
  lostConnection: boolean;
  /** The run was refused over a rate limit before it started (ADR-085): when to try again; null when it wasn't. */
  limitedUntil: number | null;
  error: string | null;
};

const idle: RunState = {
  running: false,
  base: null,
  messages: [],
  sent: null,
  draft: null,
  draftThinking: null,
  pendingTools: new Set(),
  toolOutput: new Map(),
  toolDetails: new Map(),
  speaking: null,
  compacting: false,
  workspaceStarting: false,
  waitingForWorker: false,
  contextFiles: [],
  approval: null,
  approvalOutcomes: new Map(),
  reconnecting: false,
  retry: null,
  undoing: false,
  stopping: false,
  lostConnection: false,
  limitedUntil: null,
  error: null,
};

// Tries to reopen a dropped stream before giving up; the waits add up to about half a minute.
const RECONNECT_DELAYS_MS = [500, 1000, 2000, 4000, 8000, 8000, 8000];

// Shown when the server driving a run stopped before it finished (a deploy, a crash).
const INTERRUPTED =
  "The server running this reply stopped before it finished. What was saved is kept: press Continue or send a message to go on.";

// Resolves after `ms`, or as soon as `signal` aborts.
function wait(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    const timer = setTimeout(resolve, ms);
    signal.addEventListener("abort", () => (clearTimeout(timer), resolve()), { once: true });
  });
}

// Whether this event means the run is over, so the stream closing after it is expected.
function endsRun(event: RunStreamEvent): boolean {
  return event.type === "agent_end" || (event.type === "run_snapshot" && !event.running);
}

// Applies one streamed event to the live run state.
function reduce(s: RunState, event: RunStreamEvent): RunState {
  switch (event.type) {
    case "run_snapshot": {
      const content = event.streaming?.content ?? [];
      const draft = event.streaming
        ? content.flatMap((block) => (block.type === "text" ? [block.text] : [])).join("")
        : null;
      const thinking = content.flatMap((block) => (block.type === "thinking" ? [block.thinking] : [])).join("");
      // Each running call's latest update, so a reload shows a subagent's progress at once (ADR-052).
      const progress = Object.entries(event.tool_progress ?? {});
      return {
        ...s,
        // An older API sends the whole transcript, from the first message.
        base: { start: event.start ?? 0, messages: event.messages },
        messages: [],
        sent: null,
        draft,
        draftThinking: thinking || null,
        pendingTools: new Set(event.pending_tools),
        toolOutput: new Map(progress.map(([id, partial]) => [id, textOf(partial.content)])),
        toolDetails: new Map(progress.flatMap(([id, partial]) => (partial.details ? [[id, partial.details]] : []))),
        waitingForWorker: event.queued ?? false,
        approval: event.approval ?? null,
        retry: event.retry ?? null,
        speaking: event.speaking ?? null,
      };
    }
    case "member_turn_start":
    case "member_turn_update":
      return { ...s, speaking: event.turn };
    case "member_turn_end":
      return { ...s, speaking: null };
    case "message_start":
      return event.message.role === "assistant" ? { ...s, draft: "", draftThinking: null } : s;
    case "message_update":
      if (event.event.type === "text_delta") return { ...s, draft: (s.draft ?? "") + event.event.delta };
      if (event.event.type === "thinking_delta") {
        return { ...s, draftThinking: (s.draftThinking ?? "") + event.event.delta };
      }
      return s;
    case "message_end":
      return {
        ...s,
        messages: [...s.messages, { seq: event.seq ?? null, message: event.message }],
        // In the same update as the saved copy arrives, so the prompt never shows twice or blinks.
        sent: event.message.role === "user" ? null : s.sent,
        // The turn's own message takes the live one's place in the same update, so it never shows twice or blinks.
        speaking: event.message.role === "member_turn" ? null : s.speaking,
        // The prompt's own copy comes before `run_queued`, so a message after it means a worker has the run.
        waitingForWorker: false,
        draft: null,
        draftThinking: null,
      };
    case "tool_execution_start":
      return { ...s, pendingTools: new Set(s.pendingTools).add(event.tool_call_id) };
    case "tool_execution_update": {
      const text = textOf(event.partial.content);
      const toolDetails = new Map(s.toolDetails);
      if (event.partial.details) toolDetails.set(event.tool_call_id, event.partial.details);
      return { ...s, toolOutput: new Map(s.toolOutput).set(event.tool_call_id, text), toolDetails };
    }
    case "tool_execution_end": {
      const pendingTools = new Set(s.pendingTools);
      pendingTools.delete(event.result.tool_call_id);
      // The result message replaces the live output.
      const toolOutput = new Map(s.toolOutput);
      toolOutput.delete(event.result.tool_call_id);
      const toolDetails = new Map(s.toolDetails);
      toolDetails.delete(event.result.tool_call_id);
      return { ...s, pendingTools, toolOutput, toolDetails };
    }
    case "compaction_start":
      return { ...s, compacting: true };
    case "compaction_end":
      return { ...s, compacting: false };
    case "workspace_status":
      return { ...s, workspaceStarting: event.status === "starting" };
    case "run_queued":
      return { ...s, waitingForWorker: true };
    case "context_files":
      return { ...s, contextFiles: event.files };
    case "tool_approval_request":
      return { ...s, approval: event };
    case "tool_approval_end": {
      const approval = s.approval?.tool_call_id === event.tool_call_id ? null : s.approval;
      return { ...s, approval, approvalOutcomes: new Map(s.approvalOutcomes).set(event.tool_call_id, event) };
    }
    case "agent_start":
      return { ...s, waitingForWorker: false };
    case "auto_retry_start":
      return { ...s, retry: event };
    case "auto_retry_end":
      return { ...s, retry: null };
    // Stop during a retry's wait sends no `auto_retry_end`: the run's end closes the cue.
    case "agent_end":
      return { ...s, retry: null };
    default:
      return s;
  }
}

/**
 * Run prompts against one session and show its live run.
 *
 * The server owns runs (ADR-007): leaving the page only stops listening, and
 * `serverRunning` (from the fetched session) reattaches to a run already going; pass it once the chat's newest page of
 * messages has loaded, so attaching asks only for the messages after it (ADR-077).
 * Messages queued during the run that it never picked up go back through `onUnsent`.
 */
export function useAgentRun(sessionId: string, serverRunning: boolean, onUnsent: (texts: string[]) => void) {
  const queryClient = useQueryClient();
  const [state, setState] = useState<RunState>(idle);
  // A ref as well as state: `listen` reads the latest list when the run ends, after many renders.
  const queuedRef = useRef<QueuedMessage[]>([]);
  const [queued, setQueued] = useState<QueuedMessage[]>([]);
  // The connection this hook is listening on; null when not listening.
  const controller = useRef<AbortController | null>(null);

  // The position of the newest message the loaded transcript holds, read when a stream opens: its snapshot then
  // carries only the messages after it. None before the transcript has loaded, or while the chat is empty.
  function newestLoaded(): number | undefined {
    const end = transcriptEnd(queryClient, sessionId);
    return end !== null && end > 0 ? end - 1 : undefined;
  }

  // Attaches to the session's run, asking only for what the loaded transcript lacks.
  function attach(signal: AbortSignal, lastEventId?: string) {
    return watchRun(sessionId, signal, lastEventId, newestLoaded());
  }

  // Reads one run stream into state; when it ends, swaps the live copy for the saved transcript.
  // A stream that drops before the run ends is reopened after the last event seen (ADR-028). `follows`: it attaches
  // to a run the server already has, so a refusal over a rate limit waits and tries again instead of giving up.
  async function listen(
    open: (signal: AbortSignal) => AsyncGenerator<RunStreamItem>,
    {
      undoing = false,
      sent = null,
      follows = false,
    }: { undoing?: boolean; sent?: UserMessage | null; follows?: boolean } = {},
  ) {
    if (controller.current) return;
    const abort = new AbortController();
    controller.current = abort;
    setState({ ...idle, running: true, undoing, sent });

    let error: string | null = null;
    let lost = false;
    let limitedUntil: number | null = null;
    // When the next try may open the stream again: after a refusal, not before its budget is back.
    let notBefore = 0;
    let started = false;
    let lastId: string | null = null;
    let ended = false;
    let attempt = 0;
    let source = open;

    // Applies one event to state; the same for the first stream and any reopened one.
    function handle(event: RunStreamEvent) {
      // The server has claimed the run by its first event: ask which chats run now, so the sidebar's spinner shows
      // and the chat moves to the top of the list (ADR-076).
      if (!started) {
        started = true;
        void queryClient.invalidateQueries({ queryKey: queryKeys.sessionStatus });
      }
      // A queued message the agent picked up comes back as a user `message_end`: it's no longer queued.
      if (event.type === "message_end" && event.message.role === "user") {
        const content = event.message.content;
        const index = queuedRef.current.findIndex((q) => q.content === content);
        if (index !== -1) updateQueued(queuedRef.current.toSpliced(index, 1));
        // The saved prompt's images come back as ids (ADR-077): show them from what was pasted, not fetched again.
        if (sent) primeImages(queryClient, imagesOf(content), imagesOf(sent.content));
      }
      // The run saved more since the loaded transcript's end than a snapshot carries: fetch the messages between.
      if (event.type === "run_snapshot" && (event.start ?? 0) > (transcriptEnd(queryClient, sessionId) ?? Infinity)) {
        void refreshTranscript(queryClient, sessionId).catch(() => {});
      }
      // A call that started a background task (ADR-055): show it in the task panel now, not when the run ends.
      if (event.type === "tool_execution_end" && event.result.details?.task_id) {
        void queryClient.invalidateQueries({ queryKey: queryKeys.tasks(sessionId) });
      }
      // A tool that may write finished: the files panel looks again at what it shows (ADR-058).
      if (event.type === "tool_execution_end" && mayHaveWritten(event.result.tool_name)) {
        void refreshFiles(queryClient, sessionId);
      }
      // The same for a group member's turn, whose tool calls run in its own chat (ADR-110).
      if (event.type === "message_end" && event.message.role === "member_turn" && event.message.tools?.some(mayHaveWritten)) {
        void refreshFiles(queryClient, sessionId);
      }
      // A failed compaction leaves no message behind, so its reason is kept to show once the run ends.
      if (event.type === "compaction_end" && event.error) error = event.error;
      // The agent hears why its tool failed and replies; the error stays visible once the run ends too.
      if (event.type === "workspace_status" && event.status === "failed" && event.error) {
        error = `This session's computer couldn't start: ${event.error}`;
      }
      // The server driving the run stopped or went silent (ADR-029): nothing in the transcript says so.
      if (event.type === "agent_end" && event.reason === "interrupted") error = INTERRUPTED;
      setState((s) => reduce(s, event));
    }

    try {
      while (!abort.signal.aborted) {
        try {
          for await (const { id, event } of source(abort.signal)) {
            if (id) lastId = id;
            if (attempt > 0) {
              attempt = 0;
              setState((s) => ({ ...s, reconnecting: false }));
            }
            if (endsRun(event)) ended = true;
            handle(event);
          }
        } catch (e) {
          // Stopped on purpose, refused by the server, or failed before the run sent anything: don't retry. A rate
          // limit is the exception for a stream following a run: it opens again once the wait is over.
          if (abort.signal.aborted) break;
          if (e instanceof RateLimitedError && lastId === null && !follows) {
            // Over a rate limit before anything started (ADR-085): nothing was saved, and the chat says when to try
            // again. A prompt's text goes back to the message box (`send`'s `onRefused`).
            limitedUntil = e.retryAt;
            setState((s) => ({ ...s, sent: null, limitedUntil: e.retryAt }));
            break;
          }
          if (e instanceof RateLimitedError) notBefore = e.retryAt;
          else if (e instanceof HttpError || lastId === null) {
            // fetch's own failure is a TypeError ("Failed to fetch"): name the cause instead.
            const reason = e instanceof TypeError ? UNREACHABLE : e instanceof Error ? e.message : String(e);
            error = reason;
            // Never saved as far as we know: gone with its reason shown, not left looking sent.
            setState((s) => ({ ...s, sent: null, error: reason }));
            break;
          }
        }
        if (ended || abort.signal.aborted || (lastId === null && notBefore === 0)) break;
        if (attempt >= RECONNECT_DELAYS_MS.length) {
          error = "Lost the connection to the agent. It may still be running: reconnect to see it.";
          lost = true;
          break;
        }
        setState((s) => ({ ...s, reconnecting: true }));
        await wait(Math.max(RECONNECT_DELAYS_MS[attempt], notBefore - Date.now()), abort.signal);
        notBefore = 0;
        attempt += 1;
        const after = lastId ?? undefined;
        source = (signal) => attach(signal, after);
      }
    } finally {
      // Stopped listening on purpose (unmounted): another listener may already own the state.
      if (controller.current === abort) {
        controller.current = null;
        const [refreshed] = await Promise.all([
          // The run's messages are saved now: the transcript takes them over from the live copy (ADR-077).
          refreshTranscript(queryClient, sessionId).then(
            () => true,
            () => false,
          ),
          // The chat alone: its undo points and tasks are refreshed below, and a prefix match would fetch them twice.
          queryClient.refetchQueries({ queryKey: queryKeys.session(sessionId), exact: true }),
          // The sidebar's spinner stops, and the list shows the chat's new place and name (ADR-076).
          queryClient.invalidateQueries({ queryKey: queryKeys.sessionStatus }),
          // Any run may have written files (a new undo point) or undone them (ADR-050).
          queryClient.invalidateQueries({ queryKey: queryKeys.snapshots(sessionId) }),
          // The run may have started background tasks, or brought one's result in (ADR-055).
          queryClient.invalidateQueries({ queryKey: queryKeys.tasks(sessionId) }),
          // An undo or a branch's copy changes files without a tool call; any run may have (ADR-058).
          refreshFiles(queryClient, sessionId),
        ]);
        // Kept when the transcript couldn't take them, so the run's messages don't vanish; its next refresh does.
        setState((s) => ({
          ...idle,
          error,
          lostConnection: lost,
          limitedUntil,
          ...(refreshed ? {} : { base: s.base, messages: s.messages }),
        }));
        // The run ended (max turns, error, stop) before reaching these: hand them back instead of losing them.
        if (queuedRef.current.length > 0) onUnsent(queuedRef.current.map((q) => q.content));
        updateQueued([]);
      }
    }
  }

  // Attach to a run the server already has, e.g. after a reload or from a second tab.
  // An effect, not a query: it subscribes to a stream rather than fetching data.
  useEffect(() => {
    if (!serverRunning || controller.current) return;
    void listen((signal) => attach(signal), { follows: true });
    // Set synchronously by `listen`; the cast undoes TS narrowing it to null from the check above.
    const mine = controller.current as AbortController | null;
    return () => {
      if (controller.current !== mine) return;
      mine?.abort();
      controller.current = null;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- `listen` is new each render; attach only when this flips.
  }, [serverRunning, sessionId]);

  // Leaving the page stops listening, never the run.
  useEffect(() => () => controller.current?.abort(), []);

  // `images` are data URLs from the composer (ADR-015), `mentions` its `@` picks (ADR-064). When the prompt fails
  // before any run starts (refused: a deleted file, a skill the agent can't use; or never reached the server),
  // `onRefused` gets it back, so the composer can restore what was typed instead of losing it.
  function send(content: string, images: string[] = [], mentions: Mention[] = [], onRefused?: () => void) {
    void listen(async function* (signal) {
      let started = false;
      try {
        for await (const item of streamPrompt(sessionId, content, images, signal, mentions)) {
          started = true;
          yield item;
        }
      } catch (e) {
        if (!started && !signal.aborted) onRefused?.();
        throw e;
      }
    }, { sent: typedPrompt(content, images) });
  }

  // Attach again after reopening the stream gave up (`lostConnection`), e.g. once the network is back.
  function reattach() {
    void listen((signal) => attach(signal), { follows: true });
  }

  // Have the agent answer the transcript as it stands, e.g. after an error, a stop or a server restart.
  function resume() {
    void listen((signal) => streamContinue(sessionId, signal));
  }

  // Start a saved playbook in this chat (ADR-057); its steps follow one another inside this one run.
  function runPlaybook(playbookId: string, inputs: Record<string, string>) {
    void listen((signal) => streamPlaybook(sessionId, playbookId, inputs, signal));
  }

  // Pick a stopped playbook up again: its failed or stopped step, or the next one (ADR-057 §3).
  function resumePlaybook() {
    void listen((signal) => streamPlaybookResume(sessionId, signal));
  }

  // Summarize the older part of the transcript now, instead of waiting for it to near the window.
  function compact() {
    void listen((signal) => streamCompact(sessionId, signal));
  }

  // Put the files back to how they were before a turn (ADR-050); runs like any other run of the session.
  function undo(snapshotId: string) {
    void listen((signal) => streamUndo(sessionId, snapshotId, signal), { undoing: true });
  }

  function updateQueued(next: QueuedMessage[]) {
    queuedRef.current = next;
    setQueued(next);
  }

  // Queue a message on the running agent; a 409 means no run is going. One the run never picks up
  // (it was already ending) comes back through `onUnsent` when the run ends.
  async function queue(kind: QueueKind, content: string) {
    // Listed before the request: the agent may pick it up before the response arrives.
    const item = { kind, content };
    updateQueued([...queuedRef.current, item]);
    const path = kind === "steer" ? "/sessions/{session_id}/steer" : "/sessions/{session_id}/follow-up";
    let reason: string | null;
    try {
      const { error } = await api.POST(path, { params: { path: { session_id: sessionId } }, body: { content } });
      if (!error) return;
      reason = errorMessage(error);
    } catch (e) {
      // The network failed, or a rate limit refused it, which the notice already counts down (ADR-085).
      reason = e instanceof RateLimitedError ? null : errorMessage(e);
    }
    // Not queued: the text goes back to the message box.
    updateQueued(queuedRef.current.filter((q) => q !== item));
    onUnsent([content]);
    if (reason !== null) setState((s) => ({ ...s, error: reason }));
  }

  // Stop the run on the server; the stream then ends on its own with `agent_end` (reason "aborted"), and the run's end
  // clears `stopping`. A request that fails says why and makes Stop pressable again.
  async function stop() {
    setState((s) => ({ ...s, stopping: true }));
    let reason: string | null = null;
    try {
      const { error, response } = await api.POST("/sessions/{session_id}/abort", {
        params: { path: { session_id: sessionId } },
      });
      // A 409 means the run already ended, and its stream is closing anyway. A 202 means another server
      // drives it and hasn't confirmed yet (ADR-029): the stream still ends once it has.
      if (error && response.status !== 409) reason = errorMessage(error);
    } catch (e) {
      reason = e instanceof Error ? e.message : String(e);
    }
    if (reason !== null) setState((s) => ({ ...s, stopping: false, error: `Couldn't stop the agent: ${reason}` }));
  }

  // Allow or deny the tool call the run waits on (ADR-039). The stream's `tool_approval_end` closes the
  // card; a 409 means it was already settled (another tab, the time limit), and the stream says how.
  async function answer(toolCallId: string, decision: ApprovalDecision, note?: string) {
    const { error, response } = await api.POST("/sessions/{session_id}/approvals/{tool_call_id}", {
      params: { path: { session_id: sessionId, tool_call_id: toolCallId } },
      body: { decision, note: note?.trim() || null },
    });
    if (!error) return;
    if (response.status === 409) return;
    throw new Error(errorMessage(error));
  }

  return { ...state, queued, send, queue, stop, reattach, resume, compact, undo, answer, runPlaybook, resumePlaybook };
}
