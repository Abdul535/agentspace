"use client";

import { ChevronRight, RefreshCw } from "lucide-react";

import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import type { PromptChangeMessage } from "@/lib/api/client";

type Change = PromptChangeMessage["changes"][number];

// What each change reads as in the list: the kind of thing, then what happened to it.
const WORDS: Record<Change["kind"], Record<Change["action"], string>> = {
  memory: { added: "Memory added", changed: "Memory updated", removed: "Memory removed" },
  skill: { added: "Skill added", changed: "Skill updated", removed: "Skill removed" },
  context_file: { added: "Project file added", changed: "Project file changed", removed: "Project file removed" },
  instructions: { added: "Instructions updated", changed: "Instructions updated", removed: "Instructions updated" },
};

// Things that changed while the chat was open, told to the agent with the message above (ADR-100): a divider that
// folds open to the list, so the person knows what the agent now works from.
export function PromptChangeDivider({ message }: { message: PromptChangeMessage }) {
  const count = message.changes.length;
  return (
    <Collapsible className="flex flex-col gap-2">
      <CollapsibleTrigger className="group flex items-center gap-3 text-xs text-muted-foreground hover:text-foreground">
        <div className="h-px flex-1 bg-border" />
        <span className="flex items-center gap-1.5 text-balance">
          <ChevronRight className="size-3.5 transition-transform group-data-[state=open]:rotate-90" />
          <RefreshCw className="size-3.5" strokeWidth={1.75} aria-hidden />
          Told the agent about <span className="tabular-nums">{count}</span> {count === 1 ? "change" : "changes"}
        </span>
        <div className="h-px flex-1 bg-border" />
      </CollapsibleTrigger>
      <CollapsibleContent>
        <ul className="border">
          {message.changes.map((change, index) => (
            <li
              key={`${change.kind}-${change.label}-${index}`}
              className="flex items-baseline justify-between gap-3 border-b px-2.5 py-1.5 last:border-b-0"
            >
              <span className="min-w-0 text-xs text-pretty break-words">{change.label}</span>
              <span className="shrink-0 font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
                {WORDS[change.kind][change.action]}
              </span>
            </li>
          ))}
        </ul>
        <p className="mt-1.5 text-xs text-pretty text-muted-foreground">
          These changed after the chat started. They were sent with your message, so the agent works from the latest
          version.
        </p>
      </CollapsibleContent>
    </Collapsible>
  );
}
