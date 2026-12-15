"use client";

import { Brain, ChevronRight } from "lucide-react";
import Link from "next/link";

import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import type { MemoryRecallMessage } from "@/lib/api/client";

// How each memory layer reads beside a memory, here and in the Context panel.
export const LAYERS: Record<MemoryRecallMessage["memories"][number]["scope"], string> = {
  user: "About you",
  project: "Agent's work",
  chat: "This chat",
};

// Where a chat's runs put memories in the agent's prompt (ADR-065 §4): a divider that folds open to the list.
export function MemoryRecallDivider({ message }: { message: MemoryRecallMessage }) {
  const count = message.memories.length;
  return (
    <Collapsible className="flex flex-col gap-2">
      <CollapsibleTrigger className="group flex items-center gap-3 text-xs text-muted-foreground hover:text-foreground">
        <div className="h-px flex-1 bg-border" />
        <span className="flex items-center gap-1.5 text-balance">
          <ChevronRight className="size-3.5 transition-transform group-data-[state=open]:rotate-90" />
          <Brain className="size-3.5" strokeWidth={1.75} aria-hidden />
          Remembered <span className="tabular-nums">{count}</span> {count === 1 ? "thing" : "things"} from earlier chats
        </span>
        <div className="h-px flex-1 bg-border" />
      </CollapsibleTrigger>
      <CollapsibleContent>
        <ul className="border">
          {message.memories.map((memory) => (
            <li key={memory.id} className="flex items-baseline justify-between gap-3 border-b px-2.5 py-1.5 last:border-b-0">
              <span className="text-xs text-pretty">{memory.content}</span>
              <span className="shrink-0 font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
                {LAYERS[memory.scope]}
              </span>
            </li>
          ))}
        </ul>
        <p className="mt-1.5 text-xs text-muted-foreground">
          Wrong or outdated? Tell the agent, or edit it on the{" "}
          <Link href="/memory" className="text-link underline-offset-2 hover:underline">
            Memory page
          </Link>
          .
        </p>
      </CollapsibleContent>
    </Collapsible>
  );
}

// What a `memory` call did, shown under the call outside its fold: the point of the call is that it was saved.
export function MemoryChange({ details }: { details: Record<string, unknown> | null | undefined }) {
  const change = details?.memory as { action?: string; content?: string } | undefined;
  if (!change?.content) return null;
  const verb =
    change.action === "forgot"
      ? "Forgot"
      : change.action === "updated"
        ? "Updated memory"
        : change.action === "unchanged"
          ? "Already remembered"
          : "Saved to memory";
  return (
    <p className="flex items-start gap-2 border-t px-3 py-1.5 text-xs text-pretty">
      <Brain className="mt-px size-3.5 shrink-0 text-link" strokeWidth={1.75} aria-hidden />
      <span>
        <span className="font-medium">{verb}:</span> <span className="text-muted-foreground">{change.content}</span>{" "}
        <Link href="/memory" className="text-link underline-offset-2 hover:underline">
          Manage
        </Link>
      </span>
    </p>
  );
}
