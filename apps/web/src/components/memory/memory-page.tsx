"use client";

import { Brain, CircleAlert, Loader2, Pencil, Plus, Trash2 } from "lucide-react";
import Link from "next/link";
import { useState } from "react";

import { LoadError } from "@/components/load-error";
import { Button } from "@/components/ui/button";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import { Textarea } from "@/components/ui/textarea";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { DiscardChanges, useUnsavedChanges } from "@/components/unsaved-changes";
import type { Memory, MemoryList } from "@/lib/api/client";
import { useAgents, useCreateMemory, useDeleteMemory, useMemories, useUpdateMemory } from "@/lib/api/queries";
import { cn } from "@/lib/utils";

// Which memories the list shows: every layer, or one of them.
type Filter = "all" | Memory["scope"];

const FILTERS: { value: Filter; label: string }[] = [
  { value: "all", label: "All" },
  { value: "user", label: "About you" },
  { value: "project", label: "Agents' work" },
  { value: "chat", label: "Chats" },
];

const SOURCES: Record<Memory["source"], string> = {
  agent: "Saved by the agent",
  reflector: "Learned from your chats",
  user: "Written by you",
};

// "3 hours ago", "2 days ago", or "just now", for when a memory was used or the reflector ran.
function ago(iso: string): string {
  const seconds = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
  if (seconds < 60) return "just now";
  const format = new Intl.RelativeTimeFormat(undefined, { numeric: "auto" });
  for (const [unit, size] of [
    ["day", 86_400],
    ["hour", 3_600],
    ["minute", 60],
  ] as const) {
    if (seconds >= size) return format.format(-Math.floor(seconds / size), unit);
  }
  return "just now";
}

// The Memory page: what the agent remembers between chats, by layer, with edit, delete and add (ADR-065 §6).
export function MemoryPage() {
  const memories = useMemories();
  const [filter, setFilter] = useState<Filter>("all");
  const [adding, setAdding] = useState(false);
  const list = memories.data?.memories ?? [];
  const shown = filter === "all" ? list : list.filter((memory) => memory.scope === filter);
  const full = memories.isSuccess && list.length >= memories.data.limit;

  return (
    <div className="mx-auto flex w-full max-w-2xl flex-col gap-6 p-6">
      <header className="flex items-start justify-between gap-4">
        <div className="flex flex-col gap-1">
          <h1 className="text-xl font-semibold tracking-tight text-balance">Memory</h1>
          <p className="text-sm text-pretty text-muted-foreground">
            What the agent remembers between chats. It reads the ones that fit at the start of each chat and saves
            lasting facts you tell it. Edit or delete anything here; changes apply from the next chat.
          </p>
        </div>
        {/* With no memories the empty state has its own button; one yellow button per view (DESIGN.md). */}
        {!adding && memories.isSuccess && list.length > 0 && (
          <Tooltip>
            <TooltipTrigger asChild>
              <span tabIndex={full ? 0 : undefined}>
                <Button onClick={() => setAdding(true)} disabled={full}>
                  <Plus data-icon="inline-start" />
                  New memory
                </Button>
              </span>
            </TooltipTrigger>
            <TooltipContent side="bottom">
              {full
                ? `Memory is full (${memories.data.limit}). Delete some to add more.`
                : "Write a fact for the agent to remember"}
            </TooltipContent>
          </Tooltip>
        )}
      </header>

      {memories.isSuccess && <ReflectorStatus reflector={memories.data.reflector} />}
      {adding && memories.isSuccess && (
        <MemoryForm maxContent={memories.data.max_content} onDone={() => setAdding(false)} />
      )}

      {memories.isPending && (
        <div className="flex flex-col gap-3" aria-label="Loading memories">
          <Skeleton className="h-8 w-72" />
          <Skeleton className="h-16 w-full" />
          <Skeleton className="h-16 w-full" />
          <Skeleton className="h-16 w-full" />
        </div>
      )}
      {memories.isError && (
        <LoadError
          what="your memories"
          error={memories.error}
          onRetry={() => void memories.refetch()}
          retrying={memories.isFetching}
        />
      )}
      {memories.isSuccess && list.length === 0 && !adding && (
        <div className="flex flex-col items-center gap-3 border border-dashed px-6 py-10 text-center">
          <Brain className="size-6 text-muted-foreground" strokeWidth={1.5} />
          <div className="flex flex-col gap-1">
            <p className="text-sm font-semibold">Nothing remembered yet</p>
            <p className="max-w-sm text-sm text-pretty text-muted-foreground">
              Tell the agent <span className="text-foreground">“remember that I prefer TypeScript examples”</span> in
              any chat, or write a memory yourself. It also learns from your chats once they go quiet.
            </p>
          </div>
          <Button onClick={() => setAdding(true)}>
            <Plus data-icon="inline-start" />
            Write your first memory
          </Button>
        </div>
      )}
      {memories.isSuccess && list.length > 0 && (
        <section className="flex flex-col gap-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div role="tablist" aria-label="Filter memories" className="flex border">
              {FILTERS.map(({ value, label }) => {
                const count = value === "all" ? list.length : list.filter((m) => m.scope === value).length;
                return (
                  <button
                    key={value}
                    role="tab"
                    aria-selected={filter === value}
                    onClick={() => setFilter(value)}
                    className={cn(
                      "flex items-center gap-1.5 border-r px-2.5 py-1 text-xs transition-colors last:border-r-0 hover:bg-accent",
                      "aria-selected:bg-accent aria-selected:text-foreground aria-selected:shadow-[inset_0_-2px_0_var(--primary)]",
                      filter === value ? "text-foreground" : "text-muted-foreground",
                    )}
                  >
                    {label}
                    <span className="font-mono text-[10.5px] tabular-nums text-muted-foreground">{count}</span>
                  </button>
                );
              })}
            </div>
            <span className="font-mono text-[10.5px] tracking-wider text-muted-foreground uppercase tabular-nums">
              {list.length} of {memories.data.limit}
            </span>
          </div>
          {shown.length === 0 ? (
            <p className="border border-dashed px-4 py-6 text-center text-sm text-muted-foreground">
              No memories here yet.
            </p>
          ) : (
            <ul className="flex flex-col">
              {shown.map((memory) => (
                <MemoryRow key={memory.id} memory={memory} maxContent={memories.data.max_content} />
              ))}
            </ul>
          )}
        </section>
      )}
    </div>
  );
}

// One line saying when the reflector last reread the chats, or why its last pass changed nothing.
function ReflectorStatus({ reflector }: { reflector: MemoryList["reflector"] }) {
  if (!reflector.enabled) return null;
  return (
    <p
      className={cn(
        "flex items-start gap-2 border-l-2 px-3 py-1 text-xs text-pretty",
        reflector.last_error ? "border-destructive text-destructive" : "border-input text-muted-foreground",
      )}
    >
      {reflector.last_error ? (
        <>
          <CircleAlert className="mt-px size-3.5 shrink-0" />
          <span>
            Couldn&apos;t review your recent chats: {reflector.last_error}{" "}
            {reflector.last_error.includes("API keys") && (
              <Link href="/keys" className="text-link underline underline-offset-2">
                Open API keys
              </Link>
            )}
          </span>
        </>
      ) : reflector.last_run_at ? (
        <span>
          Reviewed your recent chats {ago(reflector.last_run_at)}. New facts show up below; duplicates are merged and
          stale ones removed.
        </span>
      ) : (
        <span>Your chats are reviewed for lasting facts once they have been quiet for a while.</span>
      )}
    </p>
  );
}

// Where a memory applies: a short mono label, then (for an agent's work or a chat) its name in plain text.
function Layer({ memory }: { memory: Memory }) {
  const label = "font-mono text-[10.5px] tracking-wider uppercase";
  if (memory.scope === "user") return <span className={label}>About you</span>;
  if (memory.scope === "project") {
    return (
      <span className="flex items-baseline gap-1.5">
        <span className={label}>Agent</span>
        <span className="text-xs">{workOf(memory.agent_name)}</span>
      </span>
    );
  }
  return (
    <span className="flex min-w-0 items-baseline gap-1.5">
      <span className={label}>Chat</span>
      <Link href={`/sessions/${memory.session_id}`} className="truncate text-xs text-link hover:underline">
        {memory.session_title ?? "Untitled chat"}
      </Link>
    </span>
  );
}

// One agent's memories, named the same in the list and in the form: "Researcher's work".
function workOf(agentName: string | null | undefined): string {
  return `${agentName ?? "The default agent"}'s work`;
}

// One memory: its text, where it applies, who wrote it and when it was last used; edit and delete in place.
function MemoryRow({ memory, maxContent }: { memory: Memory; maxContent: number }) {
  const remove = useDeleteMemory();
  const [editing, setEditing] = useState(false);
  const [confirming, setConfirming] = useState(false);

  if (editing) {
    return (
      <li className="border-x border-t last:border-b">
        <MemoryForm memory={memory} maxContent={maxContent} onDone={() => setEditing(false)} />
      </li>
    );
  }
  return (
    <li className="group flex flex-col gap-2 border-x border-t bg-card px-3.5 py-3 last:border-b">
      <div className="flex items-start justify-between gap-3">
        <p className="text-sm text-pretty">{memory.content}</p>
        <div className="flex shrink-0 gap-0.5 opacity-60 transition-opacity group-focus-within:opacity-100 group-hover:opacity-100">
          <Tooltip>
            <TooltipTrigger asChild>
              <Button variant="ghost" size="sm" onClick={() => setEditing(true)} aria-label="Edit memory">
                <Pencil />
              </Button>
            </TooltipTrigger>
            <TooltipContent side="top">Edit memory</TooltipContent>
          </Tooltip>
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                variant="ghost"
                size="sm"
                className="text-destructive"
                onClick={() => {
                  remove.reset();
                  setConfirming(true);
                }}
                aria-label="Delete memory"
              >
                <Trash2 />
              </Button>
            </TooltipTrigger>
            <TooltipContent side="top">Delete memory</TooltipContent>
          </Tooltip>
        </div>
      </div>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-muted-foreground">
        <Layer memory={memory} />
        <span className="text-xs">{SOURCES[memory.source]}</span>
        <span className="text-xs tabular-nums">
          {memory.last_used_at ? `Used ${ago(memory.last_used_at)}` : "Not used in a chat yet"}
        </span>
      </div>
      {confirming && (
        <div className="flex items-center justify-end gap-2 border-t pt-2">
          <span className="mr-auto text-xs text-pretty text-muted-foreground">
            Delete this memory? New chats won&apos;t see it.
          </span>
          {/* Focus starts on the safe choice, so keyboard users land in the question they just opened. */}
          <Button variant="ghost" size="sm" onClick={() => setConfirming(false)} disabled={remove.isPending} autoFocus>
            Cancel
          </Button>
          <Button variant="destructive" size="sm" disabled={remove.isPending} onClick={() => remove.mutate(memory.id)}>
            {remove.isPending && <Loader2 className="animate-spin" data-icon="inline-start" />}
            {remove.isPending ? "Deleting…" : "Delete memory"}
          </Button>
        </div>
      )}
      {remove.isError && (
        <p role="alert" className="text-sm text-pretty text-destructive">
          Couldn&apos;t delete the memory: {remove.error.message}
        </p>
      )}
    </li>
  );
}

// Writes a new memory (about the user, or one agent's work) or edits one; checks length as the user types.
function MemoryForm({ memory, maxContent, onDone }: { memory?: Memory; maxContent: number; onDone: () => void }) {
  const create = useCreateMemory();
  const update = useUpdateMemory();
  const save = memory ? update : create;
  const agents = useAgents(!memory);
  const [content, setContent] = useState(memory?.content ?? "");
  // "user", or "project:" plus an agent id ("project:" alone is the default agent).
  const [layer, setLayer] = useState("user");
  const id = memory?.id ?? "new";
  const { asking, keep, discard, cancel, onKeyDown, cancelButton } = useUnsavedChanges({
    dirty: content !== (memory?.content ?? ""),
    saving: save.isPending,
    onClose: onDone,
  });
  const length = content.trim().length;
  const problem = !length ? "Write the fact to remember." : length > maxContent ? `At most ${maxContent} characters.` : null;

  function submit() {
    if (problem || save.isPending) return;
    if (memory) {
      update.mutate({ id: memory.id, version: memory.version, content }, { onSuccess: onDone });
      return;
    }
    const [scope, agent] = layer.split(":");
    create.mutate(
      { scope: scope as "user" | "project", content, agent_id: scope === "project" ? agent || null : null },
      { onSuccess: onDone },
    );
  }

  return (
    <form
      className="flex flex-col gap-3 border bg-card p-3.5 shadow-[inset_2px_0_0_var(--primary)]"
      onSubmit={(event) => {
        event.preventDefault();
        submit();
      }}
      onKeyDown={onKeyDown}
      aria-label={memory ? "Edit memory" : "New memory"}
    >
      <div className="flex flex-col gap-1.5">
        <div className="flex items-baseline justify-between">
          <Label htmlFor={`${id}-content`}>{memory ? "Memory" : "What should the agent remember?"}</Label>
          <span className={cn("text-xs tabular-nums", length > maxContent ? "text-destructive" : "text-muted-foreground")}>
            {length} / {maxContent}
          </span>
        </div>
        <Textarea
          id={`${id}-content`}
          value={content}
          onChange={(event) => {
            setContent(event.target.value);
            save.reset();
          }}
          placeholder="Prefers TypeScript examples, and short answers."
          rows={2}
          autoFocus
          aria-invalid={length > maxContent ? true : undefined}
        />
        <p className="text-xs text-muted-foreground">One fact, in plain words. Never a password or key: those are refused.</p>
      </div>
      {!memory && (
        <div className="flex flex-col gap-1.5">
          <Label htmlFor={`${id}-layer`}>Applies to</Label>
          <select
            id={`${id}-layer`}
            value={layer}
            onChange={(event) => setLayer(event.target.value)}
            className="h-8 border border-input bg-card px-2 text-sm outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-inset"
          >
            <option value="user">About you: every chat</option>
            <option value="project:">{workOf(null)}: its chats only</option>
            {agents.data?.map((agent) => (
              <option key={agent.id} value={`project:${agent.id}`}>
                {workOf(agent.name)}: its chats only
              </option>
            ))}
          </select>
        </div>
      )}
      {save.isError && (
        <p role="alert" className="flex items-start gap-1.5 text-sm text-pretty text-destructive">
          <CircleAlert className="mt-0.5 size-4 shrink-0" />
          <span>
            Couldn&apos;t save {memory ? "your changes" : "the memory"}: {save.error.message}
          </span>
        </p>
      )}
      {asking ? (
        <DiscardChanges onKeep={keep} onDiscard={discard} />
      ) : (
        <div className="flex justify-end gap-2">
          <Button ref={cancelButton} type="button" variant="ghost" onClick={cancel} disabled={save.isPending}>
            Cancel
          </Button>
          <Tooltip>
            {/* A span keeps the tooltip working: a disabled button gets no hover events. */}
            <TooltipTrigger asChild>
              <span tabIndex={problem || save.isPending ? 0 : undefined}>
                <Button type="submit" disabled={Boolean(problem) || save.isPending}>
                  {save.isPending && <Loader2 className="animate-spin" data-icon="inline-start" />}
                  {save.isPending ? "Saving…" : memory ? "Save changes" : "Remember this"}
                </Button>
              </span>
            </TooltipTrigger>
            <TooltipContent side="top">
              {save.isPending ? "Saving…" : (problem ?? "Saved for your next chats")}
            </TooltipContent>
          </Tooltip>
        </div>
      )}
    </form>
  );
}
