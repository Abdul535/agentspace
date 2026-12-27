"use client";

import { code } from "@streamdown/code";
import {
  AlertCircle,
  BookOpen,
  Bot,
  Brain,
  ChevronRight,
  CircleSlash,
  CornerDownRight,
  FileText,
  RotateCw,
  Undo2,
} from "lucide-react";
import type { ReactNode } from "react";
import { type AnimateOptions, Streamdown } from "streamdown";

import { PlaybookStepHeader } from "@/components/playbooks/playbook-progress";
import { ImageThumbnails } from "@/components/chat/image-thumbnails";
import { MemoryRecallDivider } from "@/components/chat/memory-cues";
import { PromptChangeDivider } from "@/components/chat/prompt-change-cue";
import { ToolCallView } from "@/components/chat/tool-call";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type {
  ApprovalDecision,
  ApprovalEnd,
  ApprovalRequest,
  AssistantMessage,
  CompactionSummaryMessage,
  FileUndoMessage,
  Message,
  TaskResultMessage,
  ToolResultMessage,
} from "@/lib/api/client";
import { type MentionContent, imagesOf, mentionsOf, textOf } from "@/lib/api/content";
import type { ShownMessage } from "@/lib/api/transcript";
import type { ToolDetails } from "@/lib/api/use-agent-run";

// Shiki highlighting for fenced code; defined once so Streamdown's memo isn't broken by a new object each render.
const plugins = { code };

// Blur-fade each streamed word in instead of letting chunks pop; staggered so a big chunk ripples in rather than flashing
// at once. Short and capped (maxBacklogMs) because it plays on every reply: a fast stream never lags behind the model.
const streamAnimation: AnimateOptions = {
  animation: "blurIn",
  sep: "word",
  duration: 200,
  stagger: 15,
  maxBacklogMs: 160,
  easing: "cubic-bezier(0.23, 1, 0.32, 1)",
};

/** The run's approval questions (ADR-039): the open one, how earlier ones ended, and how to answer. */
export type Approvals = {
  open: ApprovalRequest | null;
  outcomes: Map<string, ApprovalEnd>;
  answer: (toolCallId: string, decision: ApprovalDecision, note?: string) => Promise<void>;
};

/**
 * The transcript, or the part of it loaded: user prompts, assistant replies with their thinking and tool calls inline,
 * and notices as dividers. Tool results render inside their call. Each message is keyed and marked (`data-seq`) by its
 * place in the transcript, so older ones loading above leave every message's state, and the reader's place, alone.
 */
export function MessageList({
  entries,
  draft,
  draftThinking,
  pendingTools,
  toolOutput,
  toolDetails,
  approvals,
  running,
  working,
  afterMessage,
  actionsFor,
  replaced,
}: {
  entries: ShownMessage[];
  draft: string | null;
  draftThinking: string | null;
  pendingTools: Set<string>;
  toolOutput: Map<string, string>;
  toolDetails: Map<string, ToolDetails>;
  approvals: Approvals;
  /** A run is going: a discarded try at the end awaits its retry, and a call with no result is still running rather than unfinished. */
  running: boolean;
  /** The run is going but has nothing to show yet, so a "Working…" line holds the reply's place. */
  working: boolean;
  /** Extra controls placed after a message, by its place: each turn's undo (ADR-050), branch markers (ADR-054). */
  afterMessage?: Map<number, ReactNode>;
  /** Actions under a saved prompt or reply, by its place: "Branch from here" and "Edit and resend" (ADR-054). */
  actionsFor?: (seq: number, role: "user" | "assistant") => ReactNode;
  /** What shows in place of a message, by its place: a prompt being edited. */
  replaced?: Map<number, ReactNode>;
}) {
  const messages = entries.map((entry) => entry.message);
  const results = new Map<string, ToolResultMessage>();
  for (const message of messages) {
    if (message.role === "tool_result") results.set(message.tool_call_id, message);
  }

  // One transcript message as the chat shows it; null for roles shown elsewhere (tool results render in their call).
  const renderMessage = (message: Message, index: number): ReactNode => {
    if (message.role === "user") {
      const text = textOf(message.content);
      return (
        <div className="flex max-w-[85%] flex-col items-end gap-2 self-end">
          <ImageThumbnails images={imagesOf(message.content)} className="justify-end" />
          <UserText text={text} />
          <MentionChips mentions={mentionsOf(message.content)} />
        </div>
      );
    }
    if (message.role === "assistant") {
      if (message.retried) {
        // Last, with no run going: Stop (or a server restart) came during the wait, before the retry.
        const stopped = !running && index === messages.length - 1;
        return (
          <DiscardedTry message={message} try={tryNumber(messages, index)} stopped={stopped} />
        );
      }
      const previous = messages[index - 1];
      return (
        <AssistantReply
          message={message}
          afterRetries={previous?.role === "assistant" && previous.retried === true}
          results={results}
          pendingTools={pendingTools}
          toolOutput={toolOutput}
          toolDetails={toolDetails}
          approvals={approvals}
          running={running}
        />
      );
    }
    if (message.role === "notice") {
      return <Notice text={message.text} />;
    }
    if (message.role === "compaction_summary") {
      return <CompactionDivider message={message} />;
    }
    if (message.role === "file_undo") {
      return <UndoDivider message={message} />;
    }
    if (message.role === "task_result") {
      return <TaskResultDivider message={message} />;
    }
    if (message.role === "memory_recall") {
      return <MemoryRecallDivider message={message} />;
    }
    if (message.role === "prompt_change") {
      return <PromptChangeDivider message={message} />;
    }
    if (message.role === "playbook_step") {
      return <PlaybookStepHeader message={message} />;
    }
    return null;
  };

  return (
    <div className="flex flex-col gap-6">
      {entries.map(({ seq, message, saved }, index) => {
        const swap = replaced?.get(seq);
        // Saved prompts and kept replies can be branched from; discarded tries and failed requests can't.
        const actionable =
          saved &&
          (message.role === "user" ||
            (message.role === "assistant" && !message.retried && !["error", "aborted"].includes(message.stop_reason)));
        const actions = !swap && actionable ? actionsFor?.(seq, message.role === "user" ? "user" : "assistant") : null;
        const body =
          swap ??
          (actions ? (
            <div className="group/message flex flex-col gap-1">
              {renderMessage(message, index)}
              {actions}
            </div>
          ) : (
            renderMessage(message, index)
          ));
        const after = afterMessage?.get(seq);
        // A tool result shows inside its call: nothing of its own, unless a control goes after it.
        if (!body && !after) return null;
        return (
          <div key={seq} data-seq={seq} className="flex flex-col gap-6">
            {body}
            {after}
          </div>
        );
      })}
      {draftThinking && <Thinking text={draftThinking} streaming={!draft} />}
      {/* An empty draft has no words yet; "Working…" stands in for it. */}
      {draft && (
        <Streamdown plugins={plugins} isAnimating animated={streamAnimation}>
          {draft}
        </Streamdown>
      )}
      {working && <Working />}
    </div>
  );
}

const MENTION_ICONS = { file: FileText, skill: BookOpen, agent: Bot } as const;
// What each kind of mention gave the model, said on its chip.
function mentionNote(mention: MentionContent): string {
  if (mention.kind === "skill") return "Skill loaded for this turn";
  if (mention.kind === "agent") return "Handed to this agent as a subagent";
  if (mention.attached === "reference") return "Named only: binary or too big to attach; the agent can open it";
  if (mention.attached === "cut") return "Attached, cut at the size limit";
  return "Attached in full";
}

// A prompt's `@` mentions (ADR-064), as chips under it, each saying what the model got.
function MentionChips({ mentions }: { mentions: MentionContent[] }) {
  if (mentions.length === 0) return null;
  return (
    <ul className="flex flex-wrap justify-end gap-1.5" aria-label="Mentioned">
      {mentions.map((mention) => {
        const Icon = MENTION_ICONS[mention.kind];
        return (
          <li key={`${mention.kind}:${mention.name}`}>
            <Tooltip>
              <TooltipTrigger asChild>
                <span
                  tabIndex={0}
                  className="flex max-w-full items-center gap-1.5 border border-input bg-card px-2 py-0.5 text-xs"
                >
                  <Icon className="size-3.5 shrink-0 text-muted-foreground" strokeWidth={1.75} />
                  <span className="truncate font-mono">{mention.name}</span>
                  {mention.attached !== "full" && mention.kind === "file" && (
                    <span className="font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
                      {mention.attached === "cut" ? "cut" : "ref"}
                    </span>
                  )}
                </span>
              </TooltipTrigger>
              <TooltipContent side="bottom">{mentionNote(mention)}</TooltipContent>
            </Tooltip>
          </li>
        );
      })}
    </ul>
  );
}

// How `/skill:<name> args` reaches the transcript (ADR-044 §6): the skill's instructions, then what was typed.
const SKILL_COMMAND = /^<skill name="([^"]*)" location="[^"]*">\n([\s\S]*?)\n<\/skill>(?:\n\n([\s\S]*))?$/;

// A prompt's text; a skill command shows as a folded "Skill" block plus the typed text, not the whole SKILL.md.
function UserText({ text }: { text: string }) {
  if (!text) return null;
  const skill = SKILL_COMMAND.exec(text);
  const bubble = (content: string) => (
    <div className="rounded-2xl bg-primary px-4 py-2.5 text-pretty whitespace-pre-wrap text-primary-foreground">
      {content}
    </div>
  );
  if (!skill) return bubble(text);
  const [, name, instructions, typed] = skill;
  return (
    <>
      <Collapsible className="flex w-full flex-col items-end gap-2">
        <CollapsibleTrigger className="group flex items-center gap-1.5 border bg-card px-2.5 py-1 text-xs text-muted-foreground transition-colors duration-150 hover:text-foreground">
          <BookOpen className="size-3.5" strokeWidth={1.75} />
          Skill: <span className="font-mono text-foreground">{name.replaceAll("&amp;", "&")}</span>
          <ChevronRight className="size-3.5 transition-transform group-data-[state=open]:rotate-90" />
        </CollapsibleTrigger>
        <CollapsibleContent className="w-full border bg-card px-3 py-2 font-mono text-xs whitespace-pre-wrap text-muted-foreground">
          {instructions}
        </CollapsibleContent>
      </Collapsible>
      {typed && bubble(typed)}
    </>
  );
}

// A line for the reader, such as a model switch; the model never sees it.
function Notice({ text }: { text: string }) {
  return (
    <div role="note" className="flex items-center gap-3 text-xs text-muted-foreground">
      <div className="h-px flex-1 bg-border" />
      <span className="text-balance text-center">{text}</span>
      <div className="h-px flex-1 bg-border" />
    </div>
  );
}

// What an undo did to each path, as the divider lists it.
const UNDONE: Record<FileUndoMessage["files"][number]["change"], string> = {
  added: "removed",
  modified: "restored",
  deleted: "brought back",
};

// Where the user undid file changes (ADR-050): which files went back. The model reads it before the next prompt.
function UndoDivider({ message }: { message: FileUndoMessage }) {
  const count = message.files.length;
  const turns = message.turns === 1 ? "a turn" : `${message.turns} turns`;
  return (
    <Collapsible className="flex flex-col gap-2">
      <CollapsibleTrigger
        disabled={count === 0}
        className="group flex items-center gap-3 text-xs text-muted-foreground hover:text-foreground disabled:hover:text-muted-foreground"
      >
        <div className="h-px flex-1 bg-border" />
        <span className="flex items-center gap-1.5 text-balance">
          {count > 0 && <ChevronRight className="size-3.5 transition-transform group-data-[state=open]:rotate-90" />}
          <Undo2 className="size-3.5" strokeWidth={1.75} aria-hidden />
          Undid the file changes of {turns} ·{" "}
          <span className="tabular-nums">{count === 0 ? "no files had changed" : `${count} file${count === 1 ? "" : "s"} put back`}</span>
        </span>
        <div className="h-px flex-1 bg-border" />
      </CollapsibleTrigger>
      <CollapsibleContent>
        <ul className="border">
          {message.files.map((file) => (
            <li key={file.path} className="flex items-center justify-between gap-3 border-b px-2.5 py-1.5 last:border-b-0">
              <span className="truncate font-mono text-xs" title={file.path}>
                {file.path}
              </span>
              <span className="shrink-0 font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
                {UNDONE[file.change]}
              </span>
            </li>
          ))}
        </ul>
      </CollapsibleContent>
    </Collapsible>
  );
}

// How each way a background task ended reads on its marker.
const TASK_ENDED: Record<TaskResultMessage["status"], string> = {
  done: "finished",
  failed: "failed",
  stopped: "was stopped",
  timed_out: "ran out of time",
  interrupted: "was interrupted",
};

// Where a background task's result came back to the agent (ADR-055): not something the user typed, so it is a
// marked divider, folded open to the output the agent read.
function TaskResultDivider({ message }: { message: TaskResultMessage }) {
  const what = message.kind === "subagent" ? "Subagent" : "Background command";
  const failed = message.status !== "done" && message.status !== "stopped";
  return (
    <Collapsible className="flex flex-col gap-2">
      <CollapsibleTrigger className="group flex items-center gap-3 text-xs text-muted-foreground transition-colors duration-150 hover:text-foreground">
        <div className="h-px flex-1 bg-border" />
        <span className="flex min-w-0 items-center gap-1.5">
          <ChevronRight className="size-3.5 shrink-0 transition-transform group-data-[state=open]:rotate-90" />
          <CornerDownRight className="size-3.5 shrink-0" strokeWidth={1.75} aria-hidden />
          <span className="shrink-0">
            {what} <span className={failed ? "text-destructive" : undefined}>{TASK_ENDED[message.status]}</span> ·
          </span>
          <span className="max-w-64 truncate font-mono" title={message.label}>
            {message.label}
          </span>
          <span className="shrink-0">· sent to the agent</span>
        </span>
        <div className="h-px flex-1 bg-border" />
      </CollapsibleTrigger>
      <CollapsibleContent>
        <pre className="max-h-72 overflow-auto border border-dashed border-input bg-card px-3 py-2 font-mono text-xs whitespace-pre-wrap text-muted-foreground">
          {message.text}
        </pre>
      </CollapsibleContent>
    </Collapsible>
  );
}

// Where older messages were summarized (ADR-009). They stay visible above it; the model now reads the summary.
function CompactionDivider({ message }: { message: CompactionSummaryMessage }) {
  return (
    <Collapsible className="flex flex-col gap-2">
      <CollapsibleTrigger className="group flex items-center gap-3 text-xs text-muted-foreground hover:text-foreground">
        <div className="h-px flex-1 bg-border" />
        <span className="flex items-center gap-1">
          <ChevronRight className="size-3.5 transition-transform group-data-[state=open]:rotate-90" />
          {/* `tokens_before` is the whole context at the time (system prompt and tools too), not just what was summarized. */}
          Conversation compacted · context was about {message.tokens_before.toLocaleString()} tokens
        </span>
        <div className="h-px flex-1 bg-border" />
      </CollapsibleTrigger>
      <CollapsibleContent className="rounded-lg border bg-card px-4 py-3 text-sm">
        <Streamdown plugins={plugins}>{message.summary}</Streamdown>
      </CollapsibleContent>
    </Collapsible>
  );
}

// The model's reasoning before its answer (ADR-012): open while it streams, folded away once the reply is saved.
function Thinking({ text, streaming = false }: { text: string; streaming?: boolean }) {
  return (
    // The streamed and saved replies are different elements, so the saved one starts closed on its own.
    <Collapsible defaultOpen={streaming} className="flex flex-col gap-2">
      <CollapsibleTrigger className="group flex items-center gap-1.5 self-start text-sm text-muted-foreground hover:text-foreground">
        <Brain className="size-4" />
        <span className={streaming ? "animate-pulse" : undefined}>{streaming ? "Thinking…" : "Thought"}</span>
        <ChevronRight className="size-3.5 transition-transform group-data-[state=open]:rotate-90" />
      </CollapsibleTrigger>
      <CollapsibleContent className="border-l-2 pl-3 text-sm text-pretty whitespace-pre-wrap text-muted-foreground">
        {text}
      </CollapsibleContent>
    </Collapsible>
  );
}

// The agent is on it but has nothing to show yet. Faded in after a moment, so quick gaps between steps never flash it.
function Working() {
  return (
    <p
      role="status"
      className="flex animate-in items-center gap-2 self-start text-sm text-muted-foreground fade-in fill-mode-backwards delay-200"
    >
      <span className="size-1.5 animate-pulse rounded-full bg-primary motion-reduce:animate-none" aria-hidden />
      Working…
    </p>
  );
}

// Which try of its reply a discarded one was: 1 plus the discarded tries just before it.
function tryNumber(messages: Message[], index: number): number {
  let number = 1;
  for (let i = index - 1; i >= 0; i--) {
    const message = messages[i];
    if (message.role !== "assistant" || !message.retried) break;
    number += 1;
  }
  return number;
}

// A try that failed for a passing reason and was tried again (ADR-049): folded away, its partial text kept to read
// but marked as never sent, so it's clear the answer below replaces it.
function DiscardedTry({ message, try: number, stopped }: { message: AssistantMessage; try: number; stopped: boolean }) {
  const partial = message.content.flatMap((block) => (block.type === "text" ? [block.text] : [])).join("");
  const line = "flex items-center gap-1.5 self-start text-left text-xs text-pretty text-muted-foreground";
  const label = (
    <>
      <RotateCw className="size-3.5 shrink-0" strokeWidth={1.75} aria-hidden />
      <span>
        Try {number} failed{stopped ? "" : " and was retried"}
        {partial && ", its partial reply discarded"}: {message.error_message ?? "the model request failed"}
        {stopped && ". Stopped before the next try."}
      </span>
    </>
  );
  // Nothing streamed before it failed: just the line, no fold to open.
  if (!partial) return <p className={line}>{label}</p>;
  return (
    <Collapsible className="flex flex-col gap-2">
      <CollapsibleTrigger className={`group ${line} transition-colors duration-150 hover:text-foreground`}>
        {label}
        <ChevronRight className="size-3.5 shrink-0 transition-transform group-data-[state=open]:rotate-90" />
      </CollapsibleTrigger>
      <CollapsibleContent className="border-l-2 pl-3 text-sm text-pretty whitespace-pre-wrap text-muted-foreground">
        <span className="mb-1 block font-mono text-[10.5px] tracking-[0.06em] uppercase">
          Discarded · not sent to the model
        </span>
        {partial}
      </CollapsibleContent>
    </Collapsible>
  );
}

// One saved reply: its thinking, text and tool calls in order; a stopped or failed request is one note instead.
function AssistantReply({
  message,
  afterRetries,
  results,
  pendingTools,
  toolOutput,
  toolDetails,
  approvals,
  running,
}: {
  message: AssistantMessage;
  /** The tries just before this one failed and were retried, so a failure here means retrying ran out. */
  afterRetries: boolean;
  results: Map<string, ToolResultMessage>;
  pendingTools: Set<string>;
  toolOutput: Map<string, string>;
  toolDetails: Map<string, ToolDetails>;
  approvals: Approvals;
  running: boolean;
}) {
  // Stop is something the user did, not a failure: a muted note, never the red alert (DESIGN.md: red is for danger).
  if (message.stop_reason === "aborted") {
    return (
      <p role="note" className="flex items-start gap-2 border px-3 py-2 text-sm text-pretty text-muted-foreground">
        <CircleSlash className="mt-0.5 size-4 shrink-0" strokeWidth={1.75} aria-hidden />
        <span>
          Stopped before it finished{message.error_message ? `: ${message.error_message.replace(/\.$/, "")}` : ""}.
        </span>
      </p>
    );
  }
  if (message.stop_reason === "error") {
    return (
      <Alert variant="destructive">
        <AlertCircle />
        <AlertTitle>The model request failed</AlertTitle>
        {/* One description: the Alert's grid places only its title and one description beside the icon. */}
        {(message.error_message || afterRetries) && (
          <AlertDescription>
            {message.error_message && <p>{message.error_message}</p>}
            {afterRetries && (
              <p>
                The provider kept failing for a passing reason (busy, rate limited or a dropped connection). Wait a
                minute, then press Continue below to try again, or switch to another model.
              </p>
            )}
          </AlertDescription>
        )}
      </Alert>
    );
  }

  return (
    <div className="flex flex-col gap-2">
      {message.content.map((block, index) => {
        // Encrypted-only reasoning has no text to show; it is kept only to send back to the model.
        if (block.type === "thinking") return block.thinking.trim() ? <Thinking key={index} text={block.thinking} /> : null;
        if (block.type === "text") {
          return (
            <Streamdown key={index} plugins={plugins} mode="static">
              {block.text}
            </Streamdown>
          );
        }
        return (
          <ToolCallView
            key={block.id}
            call={block}
            result={results.get(block.id)}
            pending={pendingTools.has(block.id)}
            liveOutput={toolOutput.get(block.id)}
            liveDetails={toolDetails.get(block.id)}
            unfinished={!running && !results.has(block.id) && !pendingTools.has(block.id)}
            approval={approvals.open?.tool_call_id === block.id ? approvals.open : undefined}
            outcome={approvals.outcomes.get(block.id)}
            onAnswer={(decision, note) => approvals.answer(block.id, decision, note)}
          />
        );
      })}
    </div>
  );
}
