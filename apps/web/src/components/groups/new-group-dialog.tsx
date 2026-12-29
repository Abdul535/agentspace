"use client";

import { Bot, CircleAlert, Loader2, Plus, Users } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useId, useState } from "react";

import { LoadError } from "@/components/load-error";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { Agent } from "@/lib/api/client";
import { useAgents, useCreateGroup } from "@/lib/api/queries";
import { MAX_MEMBERS, MIN_MEMBERS } from "@/lib/groups";
import { cn } from "@/lib/utils";

// The longest name a group can have: the API's limit.
const MAX_NAME = 100;

/** "New group": opens the dialog that picks the agents (ADR-110 §7). */
export function NewGroupButton({ className }: { className?: string }) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <Tooltip>
        <TooltipTrigger asChild>
          <Button variant="outline" className={className} onClick={() => setOpen(true)}>
            <Users data-icon="inline-start" />
            New group
          </Button>
        </TooltipTrigger>
        <TooltipContent side="bottom">Several of your agents in one chat, answering you and each other</TooltipContent>
      </Tooltip>
      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent className="sm:max-w-lg">
          {/* Mounted only while open, so it starts afresh each time. */}
          <NewGroupForm onClose={() => setOpen(false)} />
        </DialogContent>
      </Dialog>
    </>
  );
}

// The dialog's inside: a name, the agents in the order they will speak, and Create.
function NewGroupForm({ onClose }: { onClose: () => void }) {
  const id = useId();
  const router = useRouter();
  const agents = useAgents();
  const create = useCreateGroup();
  const [name, setName] = useState("");
  // Ids in the order they were picked, which is the order they speak in.
  const [picked, setPicked] = useState<string[]>([]);
  const full = picked.length >= MAX_MEMBERS;
  const tooFewSaved = agents.data !== undefined && agents.data.length < MIN_MEMBERS;
  const missing = MIN_MEMBERS - picked.length;
  const blocked = create.isPending
    ? "Making the group…"
    : missing > 0
      ? `Pick ${missing === MIN_MEMBERS ? `at least ${MIN_MEMBERS} agents` : "one more agent"}`
      : null;

  // Adds an agent at the end of the line, or takes it out.
  function toggle(agentId: string) {
    setPicked((ids) => (ids.includes(agentId) ? ids.filter((other) => other !== agentId) : [...ids, agentId]));
  }

  function submit() {
    if (blocked) return;
    create.mutate(
      { name: name.trim() || null, agent_ids: picked },
      {
        onSuccess: (group) => {
          onClose();
          router.push(`/sessions/${group.id}`);
        },
      },
    );
  }

  return (
    <form
      className="contents"
      onSubmit={(event) => {
        event.preventDefault();
        submit();
      }}
    >
      <DialogHeader>
        <DialogTitle>New group</DialogTitle>
        <DialogDescription>
          The agents share one chat and one folder. They answer in turn, and can call on each other.
        </DialogDescription>
      </DialogHeader>

      {agents.isPending ? (
        <div className="flex flex-col gap-1" aria-label="Loading your agents">
          {Array.from({ length: 3 }, (_, i) => (
            <Skeleton key={i} className="h-13 w-full" />
          ))}
        </div>
      ) : agents.isError && !agents.data ? (
        <LoadError
          what="your agents"
          error={agents.error}
          onRetry={() => void agents.refetch()}
          retrying={agents.isFetching}
        />
      ) : tooFewSaved ? (
        <div className="flex flex-col items-start gap-3 border px-3 py-3">
          <p className="text-sm text-pretty text-muted-foreground">
            {agents.data?.length === 1
              ? `A group needs at least ${MIN_MEMBERS} agents, and you have one: ${agents.data[0].name}. Make another, then come back here.`
              : `A group needs at least ${MIN_MEMBERS} of your own agents, and you haven't made any yet. Make two, then come back here.`}
          </p>
          <Button size="sm" asChild>
            <Link href="/agents" onClick={onClose}>
              <Plus data-icon="inline-start" />
              New agent
            </Link>
          </Button>
        </div>
      ) : (
        <>
          <div className="flex flex-col gap-1.5">
            <div className="flex items-baseline justify-between gap-3">
              <span id={`${id}-agents`} className="text-sm font-medium">
                Agents
              </span>
              <span aria-live="polite" className="text-xs text-muted-foreground tabular-nums">
                {picked.length === 0
                  ? `Pick ${MIN_MEMBERS} to ${MAX_MEMBERS}, in the order they should speak`
                  : full
                    ? `${MAX_MEMBERS} picked, the most a group can have`
                    : `${picked.length} picked`}
              </span>
            </div>
            <div role="group" aria-labelledby={`${id}-agents`} className="flex max-h-72 flex-col overflow-y-auto border">
              {agents.data?.map((agent) => (
                <AgentOption
                  key={agent.id}
                  agent={agent}
                  place={picked.indexOf(agent.id) + 1}
                  blocked={full && !picked.includes(agent.id)}
                  locked={create.isPending}
                  onToggle={() => toggle(agent.id)}
                />
              ))}
            </div>
          </div>
          <div className="flex flex-col gap-1.5">
            <Label htmlFor={`${id}-name`}>
              Name <span className="font-normal text-muted-foreground">(optional)</span>
            </Label>
            <Input
              id={`${id}-name`}
              value={name}
              maxLength={MAX_NAME}
              readOnly={create.isPending}
              placeholder="Left empty, your first message names it"
              onChange={(event) => setName(event.target.value)}
            />
          </div>
        </>
      )}

      {create.isError && (
        <p role="alert" className="flex items-start gap-1.5 text-sm text-pretty text-destructive">
          <CircleAlert className="mt-0.5 size-4 shrink-0" />
          <span>Couldn&apos;t make the group: {create.error.message}</span>
        </p>
      )}

      <DialogFooter>
        <Button type="button" variant="ghost" onClick={onClose}>
          Cancel
        </Button>
        {/* With too few agents saved, New agent above is the one thing to press. */}
        {!tooFewSaved && (
          <Tooltip>
            {/* A span keeps the tooltip working: a disabled button gets no hover or focus events. */}
            <TooltipTrigger asChild>
              <span tabIndex={blocked ? 0 : undefined}>
                <Button type="submit" disabled={blocked !== null}>
                  {create.isPending && <Loader2 className="animate-spin" data-icon="inline-start" />}
                  {create.isPending ? "Making the group…" : "Create group"}
                </Button>
              </span>
            </TooltipTrigger>
            <TooltipContent side="top">{blocked ?? "Opens the group, ready for your first message"}</TooltipContent>
          </Tooltip>
        )}
      </DialogFooter>
    </form>
  );
}

// One agent to pick: what it is for, and its place in the speaking order once picked.
function AgentOption({
  agent,
  place,
  blocked,
  locked,
  onToggle,
}: {
  agent: Agent;
  /** 1 for the first to speak; 0 when it isn't picked. */
  place: number;
  /** The group is full, so only a picked agent can be pressed. */
  blocked: boolean;
  /** The group is being made. */
  locked: boolean;
  onToggle: () => void;
}) {
  const picked = place > 0;
  const row = (
    <button
      type="button"
      role="checkbox"
      aria-checked={picked}
      // Not `disabled`: it must still take focus and hover to say why it can't be picked.
      aria-disabled={blocked || locked || undefined}
      onClick={() => !blocked && !locked && onToggle()}
      className={cn(
        "flex w-full shrink-0 items-center gap-3 border-b px-3 py-2 text-left transition-colors outline-none last:border-b-0 hover:bg-accent focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-inset",
        picked && "bg-accent shadow-[inset_2px_0_0_var(--primary)]",
        blocked && "cursor-not-allowed opacity-50 hover:bg-transparent",
      )}
    >
      <span
        aria-hidden
        className={cn(
          "flex size-5 shrink-0 items-center justify-center border font-mono text-xs tabular-nums",
          picked ? "border-primary bg-primary text-primary-foreground" : "border-input text-muted-foreground",
        )}
      >
        {picked ? place : <Bot className="size-3" strokeWidth={1.75} />}
      </span>
      <span className="min-w-0 flex-1">
        <span className="block truncate text-sm font-medium">{agent.name}</span>
        <span className="block truncate text-xs text-muted-foreground">{agent.description || "No description"}</span>
      </span>
      {picked && <span className="sr-only">Speaks at place {place}</span>}
    </button>
  );
  if (!blocked) return row;
  return (
    <Tooltip>
      <TooltipTrigger asChild>{row}</TooltipTrigger>
      <TooltipContent side="top">A group has at most {MAX_MEMBERS} agents. Unpick one first.</TooltipContent>
    </Tooltip>
  );
}
