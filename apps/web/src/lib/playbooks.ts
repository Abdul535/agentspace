// Where a playbook stands in a chat (ADR-057 §2–§3), read from the transcript alone, as the server's
// `Follower.resume` reads it: the latest step, and how the replies after it ended.

import type { Message, PlaybookStepMessage } from "@/lib/api/client";

export type StepState = "done" | "running" | "failed" | "stopped" | "waiting" | "skipped";

export type PlaybookProgress = {
  name: string;
  steps: { title: string; source: string; state: StepState }[];
  /** The step sent last, from 0. */
  current: number;
  /** Every step answered. */
  finished: boolean;
  /** Stopped short with nothing typed since: Resume can pick it up. */
  resumable: boolean;
  /** Why it stopped short, for the strip; null while running or when finished. */
  reason: string | null;
};

// A playbook input name, as the server accepts it.
export const INPUT_NAME = /^[a-z][a-z0-9_]{0,31}$/;
// `{{name}}` in a prompt, spaces inside the braces allowed.
export const PLACEHOLDER = /\{\{\s*([a-z][a-z0-9_]{0,31})\s*\}\}/g;

// The server's limits (ADR-057 §1), checked in the form too so it says what's wrong before saving.
export const LIMITS = { name: 40, description: 200, steps: 20, inputs: 10, title: 80, prompt: 4000, value: 2000 };

// The placeholders a prompt uses, once each, in order.
export function placeholdersIn(text: string): string[] {
  return [...new Set([...text.matchAll(PLACEHOLDER)].map((m) => m[1]))];
}

// The chat's latest playbook and each step's state; null when there is none, or the user moved on after it.
export function playbookProgress(messages: Message[], running: boolean): PlaybookProgress | null {
  let last = -1;
  for (let i = messages.length - 1; i >= 0; i--) {
    if (messages[i].role === "playbook_step") {
      last = i;
      break;
    }
  }
  if (last === -1) return null;
  const current = messages[last] as PlaybookStepMessage;
  const after = messages.slice(last + 1);
  if (after.some((m) => m.role === "user")) return null;
  const first = messages.find(
    (m): m is PlaybookStepMessage => m.role === "playbook_step" && m.run === current.run && m.index === 0,
  );
  const plan = first?.plan as { title: string; source: string }[] | null | undefined;
  if (!plan) return null;

  const replies = after.filter((m) => m.role === "assistant" && !m.retried);
  const reply = replies.at(-1);
  const answered =
    reply?.role === "assistant" && !["error", "aborted"].includes(reply.stop_reason) && reply.stop_reason !== "tool_use";
  const outOfTurns = after.some((m) => m.role === "notice" && m.text.includes("used all"));
  const failed = reply?.role === "assistant" && reply.stop_reason === "error";
  const finished = answered && current.index === current.total - 1;

  const stateOf = (index: number): StepState => {
    if (index < current.index) return "done";
    if (index > current.index) return running ? "waiting" : finished ? "done" : "skipped";
    if (answered) return running ? "running" : "done";
    if (running) return "running";
    return failed ? "failed" : "stopped";
  };
  const steps = plan.map((s, index) => ({ title: s.title, source: s.source, state: stateOf(index) }));
  const stoppedShort = !running && !finished;
  const step = `Step ${current.index + 1}`;
  const reason = !stoppedShort
    ? null
    : outOfTurns
      ? `${step} used all its turns.`
      : failed
        ? `${step} failed.`
        : answered
          ? `Stopped after ${step.toLowerCase()}.`
          : `Stopped during ${step.toLowerCase()}.`;
  return { name: current.playbook, steps, current: current.index, finished, resumable: stoppedShort, reason };
}
