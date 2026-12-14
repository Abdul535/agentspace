"use client";

import { code } from "@streamdown/code";
import { AlertCircle, BookOpen, Brain, ChevronRight } from "lucide-react";
import { type AnimateOptions, Streamdown } from "streamdown";

import { ImageThumbnails } from "@/components/chat/image-thumbnails";
import { ToolCallView } from "@/components/chat/tool-call";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import type {
  ApprovalDecision,
  ApprovalEnd,
  ApprovalRequest,
  AssistantMessage,
  CompactionSummaryMessage,
  Message,
  ToolResultMessage,
} from "@/lib/api/client";
import { imageSrc, imagesOf, textOf } from "@/lib/api/content";

// Shiki highlighting for fenced code; defined once so Streamdown's memo isn't broken by a new object each render.
const plugins = { code };

// Blur-fade each streamed word in instead of letting chunks pop; staggered so a big chunk ripples in rather than flashing at once.
const streamAnimation: AnimateOptions = { animation: "blurIn", sep: "word", duration: 300, stagger: 20, easing: "ease-out" };

/** The run's approval questions (ADR-039): the open one, how earlier ones ended, and how to answer. */
export type Approvals = {
  open: ApprovalRequest | null;
  outcomes: Map<string, ApprovalEnd>;
  answer: (toolCallId: string, decision: ApprovalDecision, note?: string) => Promise<void>;
};

/** The transcript: user prompts, assistant replies with their thinking and tool calls inline, and notices as dividers. Tool results render inside their call. */
export function MessageList({
  messages,
  draft,
  draftThinking,
  pendingTools,
  toolOutput,
  approvals,
}: {
  messages: Message[];
  draft: string | null;
  draftThinking: string | null;
  pendingTools: Set<string>;
  toolOutput: Map<string, string>;
  approvals: Approvals;
}) {
  const results = new Map<string, ToolResultMessage>();
  for (const message of messages) {
    if (message.role === "tool_result") results.set(message.tool_call_id, message);
  }

  return (
    <div className="flex flex-col gap-6">
      {messages.map((message, index) => {
        if (message.role === "user") {
          const text = textOf(message.content);
          return (
            <div key={index} className="flex max-w-[85%] flex-col items-end gap-2 self-end">
              <ImageThumbnails srcs={imagesOf(message.content).map(imageSrc)} className="justify-end" />
              <UserText text={text} />
            </div>
          );
        }
        if (message.role === "assistant") {
          return (
            <AssistantReply
              key={index}
              message={message}
              results={results}
              pendingTools={pendingTools}
              toolOutput={toolOutput}
              approvals={approvals}
            />
          );
        }
        if (message.role === "notice") {
          return <Notice key={index} text={message.text} />;
        }
        if (message.role === "compaction_summary") {
          return <CompactionDivider key={index} message={message} />;
        }
        return null;
      })}
      {draftThinking && <Thinking text={draftThinking} streaming={!draft} />}
      {draft !== null && (
        <Streamdown plugins={plugins} isAnimating animated={streamAnimation}>
          {draft}
        </Streamdown>
      )}
    </div>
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

function AssistantReply({
  message,
  results,
  pendingTools,
  toolOutput,
  approvals,
}: {
  message: AssistantMessage;
  results: Map<string, ToolResultMessage>;
  pendingTools: Set<string>;
  toolOutput: Map<string, string>;
  approvals: Approvals;
}) {
  if (message.stop_reason === "error" || message.stop_reason === "aborted") {
    return (
      <Alert variant="destructive">
        <AlertCircle />
        <AlertTitle>{message.stop_reason === "aborted" ? "Stopped" : "The model request failed"}</AlertTitle>
        {message.error_message && <AlertDescription>{message.error_message}</AlertDescription>}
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
            approval={approvals.open?.tool_call_id === block.id ? approvals.open : undefined}
            outcome={approvals.outcomes.get(block.id)}
            onAnswer={(decision, note) => approvals.answer(block.id, decision, note)}
          />
        );
      })}
    </div>
  );
}
