import type { MemoryRecallMessage, Message } from "@/lib/api/client";
import { type FileContent, filesOf, imagesOf, mentionsOf, textOf } from "@/lib/api/content";

// The Context panel's facts (ADR-064), all derived from the transcript the chat already holds, so the panel needs
// no route of its own and updates with every event the run streams.

/** One workspace file the chat touched: read by the agent, written by it, or mentioned by the user. */
export type TouchedFile = { path: string; reads: number; writes: number; mentioned: boolean };

/** One tool and how the chat used it. */
export type ToolUse = { name: string; calls: number; failed: number; running: number };

/** How a skill came to be loaded: mentioned with `@`, run as `/skill:`, or read by the agent from its list. */
export type SkillLoad = { name: string; how: "mentioned" | "command" | "read" };

/** How full the model's window is: the tokens its next request carries, and whether that is only an estimate. */
export type WindowUse = { tokens: number; estimated: boolean } | null;

export type SessionContext = {
  outputs: FileContent[];
  files: TouchedFile[];
  tools: ToolUse[];
  skills: SkillLoad[];
  /** The memories the model reads in this chat: its latest pick, until a compaction makes it pick again (ADR-065). */
  memories: MemoryRecallMessage["memories"];
  /** Null before anything was said. */
  window: WindowUse;
};

const READS = new Set(["read"]);
const WRITES = new Set(["write", "edit"]);
// The server's rough count (ADR-009): characters ÷ 4, and a fixed amount per image.
const CHARS_PER_TOKEN = 4;
const IMAGE_CHARS = 4800;
// A `/skill:` command's block at the start of a prompt (ADR-044 §6).
const SKILL_COMMAND = /^<skill name="([^"]*)"/;

/** A tool's `path` argument as the files panel names it: from the workspace root, no `./`. */
function normalPath(path: string): string {
  return path.replace(/^(\.\/)+/, "").replace(/\/+$/, "");
}

/** The skill a `read` of this path loads, when it is a skill's SKILL.md (the agent loading it, ADR-016). */
function skillOfPath(path: string): string | null {
  const match = /\/([^/]+)\/SKILL\.md$/.exec(path);
  return match ? match[1] : null;
}

/** Everything the Context panel shows, from the transcript (saved plus live) and the calls still running. */
export function sessionContext(messages: Message[], pendingTools: Set<string>): SessionContext {
  const outputs: FileContent[] = [];
  const files = new Map<string, TouchedFile>();
  const tools = new Map<string, ToolUse>();
  const skills = new Map<string, SkillLoad>();
  const failed = new Set<string>();
  const touch = (path: string) => {
    const key = normalPath(path);
    const entry = files.get(key) ?? { path: key, reads: 0, writes: 0, mentioned: false };
    files.set(key, entry);
    return entry;
  };
  const loadSkill = (name: string, how: SkillLoad["how"]) => {
    if (!skills.has(name)) skills.set(name, { name, how });
  };

  for (const message of messages) {
    if (message.role === "tool_result") {
      if (message.is_error) failed.add(message.tool_call_id);
      outputs.push(...filesOf(message.content));
    }
  }

  for (const message of messages) {
    if (message.role === "user") {
      for (const mention of mentionsOf(message.content)) {
        if (mention.kind === "file") touch(mention.name).mentioned = true;
        if (mention.kind === "skill") loadSkill(mention.name, "mentioned");
      }
      const command = SKILL_COMMAND.exec(textOf(message.content));
      if (command) loadSkill(command[1].replaceAll("&amp;", "&"), "command");
    }
    if (message.role !== "assistant" || message.retried) continue;
    for (const block of message.content) {
      if (block.type !== "tool_call") continue;
      const use = tools.get(block.name) ?? { name: block.name, calls: 0, failed: 0, running: 0 };
      use.calls += 1;
      if (failed.has(block.id)) use.failed += 1;
      if (pendingTools.has(block.id)) use.running += 1;
      tools.set(block.name, use);
      const path = typeof block.arguments.path === "string" ? block.arguments.path : null;
      if (!path || failed.has(block.id)) continue;
      const skill = READS.has(block.name) ? skillOfPath(path) : null;
      if (skill) loadSkill(skill, "read");
      else if (READS.has(block.name)) touch(path).reads += 1;
      else if (WRITES.has(block.name)) touch(path).writes += 1;
    }
  }

  return {
    outputs,
    files: [...files.values()].sort((a, b) => b.writes - a.writes || a.path.localeCompare(b.path)),
    tools: [...tools.values()].sort((a, b) => b.calls - a.calls || a.name.localeCompare(b.name)),
    skills: [...skills.values()],
    memories: recalledMemories(messages),
    window: windowUse(messages),
  };
}

/** The messages the model reads: after a compaction, its summary, the messages it kept, and what came after. */
function modelContext(messages: Message[]): Message[] {
  const at = messages.findLastIndex((m) => m.role === "compaction_summary");
  if (at === -1) return messages;
  const summary = messages[at];
  const kept = summary.role === "compaction_summary" ? summary.kept : 0;
  const keptMessages = messages.slice(Math.max(0, at - kept), at).filter((m) => m.role !== "compaction_summary");
  return [summary, ...keptMessages, ...messages.slice(at + 1)];
}

/** The chat's latest memory pick the model still reads; none once a compaction came after it (ADR-065). */
function recalledMemories(messages: Message[]): MemoryRecallMessage["memories"] {
  const pick = modelContext(messages).findLast((m) => m.role === "memory_recall");
  return pick?.role === "memory_recall" ? pick.memories : [];
}

/** About how many tokens one message adds to the window, as the server estimates it. */
function estimate(message: Message): number {
  switch (message.role) {
    case "user":
    case "tool_result": {
      const mentioned = mentionsOf(message.content).reduce((n, m) => n + m.text.length, 0);
      return Math.floor((textOf(message.content).length + mentioned + IMAGE_CHARS * imagesOf(message.content).length) / CHARS_PER_TOKEN);
    }
    case "assistant":
      return Math.floor(
        message.content.reduce(
          (n, b) =>
            n +
            (b.type === "text" ? b.text.length : b.type === "thinking" ? b.thinking.length : b.name.length + JSON.stringify(b.arguments).length),
          0,
        ) / CHARS_PER_TOKEN,
      );
    case "compaction_summary":
      return Math.floor(message.summary.length / CHARS_PER_TOKEN);
    default:
      return 0;
  }
}

// The last good reply's reported usage is exact for everything up to it; what came after is estimated (ADR-009).
function windowUse(messages: Message[]): WindowUse {
  const context = modelContext(messages);
  if (context.length === 0) return null;
  for (let i = context.length - 1; i >= 0; i--) {
    const message = context[i];
    if (message.role !== "assistant" || message.stop_reason === "error" || message.stop_reason === "aborted") continue;
    const reported = (message.usage?.input ?? 0) + (message.usage?.output ?? 0);
    if (reported > 0) {
      const after = context.slice(i + 1).reduce((n, m) => n + estimate(m), 0);
      return { tokens: reported + after, estimated: after > 0 };
    }
  }
  return { tokens: context.reduce((n, m) => n + estimate(m), 0), estimated: true };
}
