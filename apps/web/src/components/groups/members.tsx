"use client";

import { ArrowUpRight, Bot, ChevronDown, CircleAlert, LoaderCircle, Plus, Users, X } from "lucide-react";
import Link from "next/link";
import { type ReactElement, useState } from "react";

import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Skeleton } from "@/components/ui/skeleton";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { GroupMember } from "@/lib/api/client";
import { useAddMember, useAgents, useRemoveMember } from "@/lib/api/queries";
import { MAX_MEMBERS, MIN_MEMBERS } from "@/lib/groups";

// A button with its tooltip, which still shows while the button is disabled: the span takes the hover and focus.
function Hinted({ hint, disabled, children }: { hint: string; disabled: boolean; children: ReactElement }) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span tabIndex={disabled ? 0 : undefined} aria-label={disabled ? hint : undefined} className="shrink-0">
          {children}
        </span>
      </TooltipTrigger>
      <TooltipContent side="top">{hint}</TooltipContent>
    </Tooltip>
  );
}

/** The group's header button: how many agents are in it, opening the panel that adds and removes them (ADR-110 §7). */
export function Members({
  groupId,
  members,
  blocked,
  open,
  onOpenChange,
}: {
  groupId: string;
  members: GroupMember[];
  /** Why agents can't come or go right now; null when they can. */
  blocked: string | null;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  // One whose agent was deleted isn't counted, here or by the server: it can't answer.
  const speakers = members.filter((member) => member.can_speak).length;
  const count = `${speakers} ${speakers === 1 ? "agent" : "agents"}`;
  return (
    <Popover open={open} onOpenChange={onOpenChange}>
      <Tooltip>
        <TooltipTrigger asChild>
          <PopoverTrigger asChild>
            <Button variant="outline" size="sm" aria-label={`${count} in this group. See, add or remove them`}>
              <Users />
              <span className="tabular-nums">{count}</span>
              <ChevronDown className="text-muted-foreground" />
            </Button>
          </PopoverTrigger>
        </TooltipTrigger>
        <TooltipContent side="bottom">
          {members.length > 0 ? members.map((member) => member.name).join(", ") : "Nobody is in this group"}
        </TooltipContent>
      </Tooltip>
      <PopoverContent
        align="start"
        className="w-80 gap-0 p-0"
        aria-label="Agents in this group"
        // The panel takes the focus, not its first button, whose tooltip would then open by itself.
        onOpenAutoFocus={(event) => {
          event.preventDefault();
          (event.currentTarget as HTMLElement).focus();
        }}
      >
        <MemberList groupId={groupId} members={members} blocked={blocked} />
        <AddMembers groupId={groupId} members={members} blocked={blocked} />
        {blocked && <p className="border-t px-3 py-2 text-xs text-pretty text-muted-foreground">{blocked}</p>}
      </PopoverContent>
    </Popover>
  );
}

// Who is in the group, in speaking order, each with a way to its own chat and a way out.
function MemberList({ groupId, members, blocked }: { groupId: string; members: GroupMember[]; blocked: string | null }) {
  const remove = useRemoveMember(groupId);
  // The member being asked about: leaving can't be taken back whole, since one added again starts a new chat.
  const [asking, setAsking] = useState<string | null>(null);

  return (
    <section aria-label="In this group">
      <h2 className="flex items-center justify-between border-b bg-muted px-3 py-1.5 font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
        In this group
        <span className="tabular-nums">
          {members.filter((member) => member.can_speak).length} of {MAX_MEMBERS}
        </span>
      </h2>
      {members.length === 0 && (
        <p className="px-3 py-2 text-xs text-muted-foreground">
          Nobody. Add at least {MIN_MEMBERS} agents to talk here.
        </p>
      )}
      <ul className="max-h-64 overflow-y-auto">
        {members.map((member) => {
          const removing = remove.isPending && remove.variables === member.id;
          return (
            <li key={member.id} className="border-b px-3 py-1.5 last:border-b-0">
              <div className="flex items-center gap-2">
                <Bot className="size-4 shrink-0 text-muted-foreground" strokeWidth={1.75} aria-hidden />
                <span className="min-w-0 flex-1">
                  <span className="block truncate text-sm font-medium">{member.name}</span>
                  {member.can_speak ? (
                    <span className="block truncate font-mono text-xs text-muted-foreground">@{member.handle}</span>
                  ) : (
                    <span className="block text-xs text-pretty text-destructive">
                      Its agent was deleted, so it can&apos;t answer
                    </span>
                  )}
                </span>
                <Hinted hint={`See what ${member.name} did in its own chat`} disabled={false}>
                  <Button variant="ghost" size="icon-sm" asChild>
                    <Link href={`/sessions/${member.session_id}`} aria-label={`Open ${member.name}'s own chat`}>
                      <ArrowUpRight />
                    </Link>
                  </Button>
                </Hinted>
                <Hinted hint={blocked ?? `Remove ${member.name}`} disabled={blocked !== null}>
                  <Button
                    variant="ghost"
                    size="icon-sm"
                    disabled={blocked !== null || remove.isPending}
                    aria-label={`Remove ${member.name}`}
                    aria-expanded={asking === member.id}
                    onClick={() => {
                      remove.reset();
                      setAsking(asking === member.id ? null : member.id);
                    }}
                  >
                    {removing ? <LoaderCircle className="animate-spin" /> : <X />}
                  </Button>
                </Hinted>
              </div>
              {asking === member.id && (
                <div className="mt-1.5 mb-1 flex animate-in flex-col gap-2 border bg-background px-2.5 py-2 text-xs duration-150 fade-in">
                  <p className="text-pretty text-muted-foreground">
                    What {member.name} said stays. If you add it again later, it starts without remembering this group.
                  </p>
                  {remove.isError && (
                    <p role="alert" className="text-pretty text-destructive">
                      Couldn&apos;t remove it: {remove.error.message}
                    </p>
                  )}
                  <div className="flex justify-end gap-2">
                    <Button size="sm" variant="ghost" disabled={remove.isPending} onClick={() => setAsking(null)}>
                      Cancel
                    </Button>
                    <Button
                      size="sm"
                      variant="destructive"
                      disabled={remove.isPending || blocked !== null}
                      onClick={() => remove.mutate(member.id, { onSuccess: () => setAsking(null) })}
                    >
                      {removing && <LoaderCircle className="animate-spin" />}
                      {removing ? "Removing…" : "Remove"}
                    </Button>
                  </div>
                </div>
              )}
            </li>
          );
        })}
      </ul>
    </section>
  );
}

// The user's other agents, one press from joining.
function AddMembers({ groupId, members, blocked }: { groupId: string; members: GroupMember[]; blocked: string | null }) {
  const agents = useAgents();
  const add = useAddMember(groupId);
  const inGroup = new Set(members.map((member) => member.agent_id));
  const others = agents.data?.filter((agent) => !inGroup.has(agent.id)) ?? [];
  // One whose agent was deleted takes no place: the server counts only those who can speak.
  const full = members.filter((member) => member.can_speak).length >= MAX_MEMBERS;
  const why = blocked ?? (full ? `A group has at most ${MAX_MEMBERS} agents. Remove one first.` : null);

  return (
    <section aria-label="Add an agent">
      <h2 className="border-y bg-muted px-3 py-1.5 font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
        Add an agent
      </h2>
      {agents.isPending && <Skeleton className="m-2 h-9" />}
      {agents.isError && !agents.data && (
        <p role="alert" className="flex items-center justify-between gap-2 px-3 py-2 text-xs text-destructive">
          <span className="text-pretty">Couldn&apos;t load your agents: {agents.error.message}</span>
          <Button size="xs" variant="outline" onClick={() => void agents.refetch()}>
            Retry
          </Button>
        </p>
      )}
      {agents.data && others.length === 0 && (
        <p className="px-3 py-2 text-xs text-pretty text-muted-foreground">
          All your agents are in this group.{" "}
          <Link href="/agents" className="text-link underline-offset-2 hover:underline">
            Make another
          </Link>
        </p>
      )}
      <ul className="max-h-48 overflow-y-auto">
        {others.map((agent) => {
          const adding = add.isPending && add.variables === agent.id;
          return (
            <li key={agent.id} className="flex items-center gap-2 border-b px-3 py-1.5 last:border-b-0">
              <span className="min-w-0 flex-1">
                <span className="block truncate text-sm font-medium">{agent.name}</span>
                <span className="block truncate text-xs text-muted-foreground">
                  {agent.description || "No description"}
                </span>
              </span>
              <Hinted hint={why ?? `${agent.name} joins last, and answers from your next message`} disabled={why !== null}>
                <Button
                  variant="outline"
                  size="sm"
                  disabled={why !== null || add.isPending}
                  aria-label={`Add ${agent.name}`}
                  onClick={() => add.mutate(agent.id)}
                >
                  {adding ? <LoaderCircle className="animate-spin" /> : <Plus />}
                  Add
                </Button>
              </Hinted>
            </li>
          );
        })}
      </ul>
      {add.isError && (
        <p role="alert" className="flex items-start gap-1.5 border-t px-3 py-2 text-xs text-pretty text-destructive">
          <CircleAlert className="mt-px size-3.5 shrink-0" />
          Couldn&apos;t add it: {add.error.message}
        </p>
      )}
    </section>
  );
}
