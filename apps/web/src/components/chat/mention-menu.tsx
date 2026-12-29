"use client";

import { BookOpen, Bot, CircleAlert, FileText, Loader2, Lock, Plus, RotateCw, Users } from "lucide-react";
import Link from "next/link";
import { type ReactNode, useEffect, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import type { Agent, GroupMember } from "@/lib/api/client";
import { useFileSearch } from "@/lib/api/files";
import { useAgents, useSkills } from "@/lib/api/queries";
import { type MemberPick, type MentionPick, pickKey, rankByQuery } from "@/lib/mentions";
import { cn } from "@/lib/utils";

export const MENTION_MENU_ID = "mention-menu";

// Each group shows at most this many rows; typing more of the name finds the rest.
const PER_GROUP = 6;

/** The id of one option, for the textarea's `aria-activedescendant`. */
export function mentionOptionId(index: number): string {
  return `${MENTION_MENU_ID}-option-${index}`;
}

/** What the chat may mention, from the agent it runs as (ADR-059): which skills, and whether it can hand off. */
export type MentionRules = {
  /** The chat whose files `@` offers; null before its first message makes it (ADR-097), when it has no files. */
  sessionId: string | null;
  /** The chat's custom agent; null for the default agent. */
  agent: { id: string; name: string; skills: string[] } | null;
  /** Why this chat can't hand work to another agent, or null when it can. */
  handOffBlocked: string | null;
  /** A group's members (ADR-110): then `@` offers them and nothing else. */
  members?: GroupMember[];
};

/** One row of the menu: what picking it adds, and why it can't be picked when it can't. */
export type MentionOption = { pick: MentionPick | MemberPick; detail: string; disabled: string | null };

type GroupState = {
  status: "pending" | "error" | "success";
  error: string | null;
  retry: () => void;
  /** Shown instead of rows when the group has none: why, and what to do. */
  empty: ReactNode;
};

// Waits until typing pauses, so a fast typist sends one search, not one per key.
function useSettled(value: string, ms: number): string {
  const [settled, setSettled] = useState(value);
  useEffect(() => {
    const timer = setTimeout(() => setSettled(value), ms);
    return () => clearTimeout(timer);
  }, [value, ms]);
  return settled;
}

// Every member, as one pick.
const ALL_MEMBERS: MemberPick = { kind: "member", handle: "all", name: "Everyone" };

// The one group of rows a group chat's menu has: everyone, then each member.
function memberOptions(members: GroupMember[], agents: Agent[], query: string): MentionOption[] {
  const rows: MentionOption[] = [
    { pick: ALL_MEMBERS, detail: "Every agent answers, in turn", disabled: null },
    ...members.map((member): MentionOption => ({
      pick: { kind: "member", handle: member.handle, name: member.name },
      // What it is for, once the agents have loaded; its name until then.
      detail: agents.find((agent) => agent.id === member.agent_id)?.description || member.name,
      disabled: member.can_speak ? null : "Its agent was deleted, so it can't answer.",
    })),
  ];
  return rankByQuery(rows, query, ({ pick }) => (pick.kind === "member" ? `${pick.handle} ${pick.name}` : ""));
}

/** The menu's options for `query`, files then skills then agents, and each group's loading or empty state. */
export function useMentionOptions(query: string, open: boolean, rules: MentionRules) {
  const search = useSettled(query, 150);
  const { members } = rules;
  const general = open && !members;
  const files = useFileSearch(rules.sessionId ?? "", search, general && rules.sessionId !== null);
  const skills = useSkills(general);
  const agents = useAgents(open);

  const fileData = files.data;
  const away = fileData && fileData.status !== "ready" ? fileData : null;
  const fileOptions: MentionOption[] =
    fileData?.status === "ready"
      ? fileData.paths.slice(0, PER_GROUP).map((path) => ({
          pick: { kind: "file", path },
          detail: path.includes("/") ? path.slice(0, path.lastIndexOf("/")) : "Top folder",
          disabled: null,
        }))
      : [];

  const skillOptions: MentionOption[] = rankByQuery(skills.data?.skills ?? [], query, (s) => s.name)
    .slice(0, PER_GROUP)
    .map((skill) => ({
      pick: { kind: "skill", name: skill.name },
      detail: skill.description,
      disabled:
        rules.agent && !rules.agent.skills.includes(skill.name)
          ? `${rules.agent.name} isn't allowed this skill. Edit the agent to add it.`
          : null,
    }));

  const agentOptions: MentionOption[] = rankByQuery(agents.data ?? [], query, (a) => a.name)
    .slice(0, PER_GROUP)
    .map((agent) => ({
      pick: { kind: "agent", id: agent.id, name: agent.name },
      detail: agent.description || "Takes the task as a subagent",
      disabled:
        rules.agent?.id === agent.id ? "This chat already runs as this agent." : rules.handOffBlocked,
    }));

  const all: { title: string; options: MentionOption[]; state: GroupState }[] = [
    {
      title: "Files",
      options: fileOptions,
      state: {
        status: files.status,
        error: files.error?.message ?? null,
        retry: () => void files.refetch(),
        empty: away ? (
          away.status === "asleep" ? (
            <>This chat&apos;s computer is asleep. Wake it in Files to mention its files.</>
          ) : away.status === "no_key" ? (
            <>Add your Daytona API key to mention files.</>
          ) : (
            <>No files yet. Files the agent writes show up here.</>
          )
        ) : query ? (
          <>
            No file path contains <span className="font-mono text-foreground">{query}</span>.
          </>
        ) : (
          <>No files yet.</>
        ),
      },
    },
    {
      title: "Skills",
      options: skillOptions,
      state: {
        status: skills.status,
        error: skills.error?.message ?? null,
        retry: () => void skills.refetch(),
        empty: (skills.data?.skills.length ?? 0) === 0 ? <>No skills yet.</> : <>No skill matches.</>,
      },
    },
    {
      title: "Agents",
      options: agentOptions,
      state: {
        status: agents.status,
        error: agents.error?.message ?? null,
        retry: () => void agents.refetch(),
        empty:
          (agents.data?.length ?? 0) === 0 ? (
            <>
              No custom agents yet.{" "}
              <Link href="/agents" className="text-link underline-offset-2 hover:underline">
                Make one
              </Link>
            </>
          ) : (
            <>No agent matches.</>
          ),
      },
    },
  ];
  // A chat not made yet has no workspace, so no Files group to show as loading or empty.
  const groups = members
    ? [
        {
          title: "Agents in this group",
          options: memberOptions(members, agents.data ?? [], query),
          state: { status: "success", error: null, retry: () => {}, empty: <>No agent in this group matches.</> } as GroupState,
        },
      ]
    : rules.sessionId === null
      ? all.filter((group) => group.title !== "Files")
      : all;
  const truncated = fileData?.status === "ready" && fileData.truncated;
  return { groups, options: groups.flatMap((g) => g.options), searching: files.isFetching, truncated };
}

const ICONS = { file: FileText, skill: BookOpen, agent: Bot, member: Bot } as const;

/**
 * The composer's `@` menu (ADR-064): files of this chat's workspace, skills and custom agents, above the input.
 * Focus stays in the textarea, which drives it with the keyboard; this only shows the list and takes mouse picks.
 */
export function MentionMenu({
  query,
  groups,
  active,
  searching,
  truncated,
  onHover,
  onPick,
}: {
  query: string;
  groups: ReturnType<typeof useMentionOptions>["groups"];
  active: number;
  searching: boolean;
  truncated: boolean;
  onHover: (index: number) => void;
  onPick: (option: MentionOption) => void;
}) {
  const list = useRef<HTMLDivElement>(null);

  // Keep the highlighted option in view as the arrow keys move past the visible ones.
  useEffect(() => {
    list.current?.querySelector(`#${mentionOptionId(active)}`)?.scrollIntoView({ block: "nearest" });
  }, [active]);

  let index = -1;
  return (
    <div className="absolute inset-x-0 bottom-full z-20 mb-2 flex max-h-96 flex-col border bg-popover text-popover-foreground shadow-[0_8px_24px_rgb(0_0_0/.35)]">
      <div className="flex items-center justify-between border-b bg-muted px-3 py-1.5 font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
        <span className="flex items-center gap-1.5">
          Mention {query && <span className="normal-case">“{query}”</span>}
          {searching && <Loader2 className="size-3 animate-spin" aria-label="Searching" />}
        </span>
        <span className="hidden sm:inline">↑↓ move · Enter pick · Esc close</span>
      </div>
      <div
        ref={list}
        id={MENTION_MENU_ID}
        role="listbox"
        aria-label="What you can mention"
        className="min-h-0 flex-1 overflow-y-auto"
      >
        {groups.map((group) => (
          <div key={group.title} role="group" aria-label={group.title} className="border-b py-1 last:border-b-0">
            <p className="px-3 pt-1 pb-0.5 font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
              {group.title}
            </p>
            {group.state.status === "pending" && group.options.length === 0 ? (
              <p role="status" className="flex items-center gap-2 px-3 py-1.5 text-xs text-muted-foreground">
                <Loader2 className="size-3.5 animate-spin" />
                Loading {group.title.toLowerCase()}…
              </p>
            ) : group.state.status === "error" && group.options.length === 0 ? (
              <div role="alert" className="flex items-center justify-between gap-3 px-3 py-1 text-xs">
                <span className="flex items-center gap-1.5 text-pretty text-destructive">
                  <CircleAlert className="size-3.5 shrink-0" />
                  Couldn&apos;t load {group.title.toLowerCase()}: {group.state.error}
                </span>
                {/* Mouse down would move focus out of the textarea; keep it there. */}
                <Button size="xs" variant="outline" onMouseDown={(e) => e.preventDefault()} onClick={group.state.retry}>
                  <RotateCw data-icon="inline-start" />
                  Retry
                </Button>
              </div>
            ) : group.options.length === 0 ? (
              <p className="px-3 py-1.5 text-xs text-pretty text-muted-foreground">{group.state.empty}</p>
            ) : (
              group.options.map((option) => {
                index += 1;
                const at = index;
                const { pick } = option;
                const everyone = pick === ALL_MEMBERS;
                const Icon = option.disabled ? Lock : everyone ? Users : ICONS[pick.kind];
                const label =
                  pick.kind === "file" ? pick.path.split("/").at(-1) : pick.kind === "member" ? `@${pick.handle}` : pick.name;
                return (
                  <div
                    key={pickKey(option.pick)}
                    id={mentionOptionId(at)}
                    role="option"
                    aria-selected={at === active}
                    aria-disabled={option.disabled ? true : undefined}
                    title={option.disabled ?? undefined}
                    // No transition: the arrow keys move this highlight, and it must keep up with them.
                    className={cn(
                      "flex cursor-pointer items-baseline gap-2 px-3 py-1.5 text-sm",
                      at === active && "bg-accent shadow-[inset_2px_0_0_var(--primary)]",
                      option.disabled && "cursor-not-allowed",
                    )}
                    onMouseDown={(e) => e.preventDefault()}
                    onMouseMove={() => onHover(at)}
                    onClick={() => onPick(option)}
                  >
                    <Icon className="size-3.5 shrink-0 self-center text-muted-foreground" strokeWidth={1.75} />
                    <span
                      className={cn(
                        "shrink-0 truncate font-mono text-xs font-semibold",
                        option.disabled && "text-muted-foreground",
                      )}
                    >
                      {label}
                    </span>
                    {/* The reason a row can't be picked is written out, so keyboard and screen-reader users get it too. */}
                    <span className={cn("truncate text-xs", option.disabled ? "text-foreground/80" : "text-muted-foreground")}>
                      {option.disabled ?? option.detail}
                    </span>
                  </div>
                );
              })
            )}
          </div>
        ))}
      </div>
      {truncated && (
        <p className="border-t px-3 py-1.5 text-xs text-muted-foreground">
          Lots of files: only some were searched. Type more of the path.
        </p>
      )}
      <div className="border-t px-1 py-1">
        <Link
          href="/agents"
          className="flex items-center gap-2 px-2 py-1.5 text-xs text-muted-foreground transition-colors duration-150 hover:bg-accent hover:text-foreground"
          onMouseDown={(e) => e.preventDefault()}
        >
          <Plus className="size-3.5" strokeWidth={1.75} />
          Manage agents
        </Link>
      </div>
    </div>
  );
}
