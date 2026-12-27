"use client";

import { Bot, ChevronsUpDown, LoaderCircle, Plus, Settings2 } from "lucide-react";
import { useRouter } from "next/navigation";
import { useState } from "react";

import { modelNameFor } from "@/components/chat/model-list";
import type { SettingsEditor } from "@/components/chat/settings-editor";
import { NewSessionButton } from "@/components/new-session-button";
import { Button } from "@/components/ui/button";
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
  CommandSeparator,
} from "@/components/ui/command";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { useAgents, useDefaultAgent, useModels } from "@/lib/api/queries";

// cmdk needs a value per item; no agent id is this, so it stands for the default agent.
const DEFAULT_VALUE = "__default__";

/**
 * Above the composer of a chat with no messages yet: which agent the chat will run as (ADR-059 §2). Picking one
 * switches the chat to it, with its model. After the first message the chat keeps its agent, so this is gone and
 * the header's `AgentLabel` says which one it is.
 */
export function AgentPicker({
  editor: switchTo,
  agentId,
  agentName,
  running,
}: {
  /** Saves a pick: on the chat, or for the chat its first message makes (ADR-097). */
  editor: SettingsEditor;
  agentId: string | null;
  agentName: string | null;
  running: boolean;
}) {
  const [open, setOpen] = useState(false);
  const router = useRouter();
  const agents = useAgents();
  const models = useModels().data?.models;
  const defaultAgent = useDefaultAgent();
  const current = agents.data?.find((a) => a.id === agentId);
  const pendingName =
    switchTo.pending && switchTo.variables?.agent_id !== undefined
      ? (agents.data?.find((a) => a.id === switchTo.variables?.agent_id)?.name ?? "Default agent")
      : null;
  const shown = pendingName ?? agentName ?? "Default agent";
  const tools = agentId ? current?.tools : defaultAgent.data?.tools;

  function select(value: string) {
    const next = value === DEFAULT_VALUE ? null : value;
    if (next === agentId) return setOpen(false);
    switchTo.apply({ agent_id: next }, () => setOpen(false));
  }

  return (
    <div className="mb-2 flex flex-wrap items-center gap-2 text-xs">
      <span className="font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">Agent</span>
      <Popover open={open} onOpenChange={setOpen}>
        <Tooltip>
          <TooltipTrigger asChild>
            <PopoverTrigger asChild>
              <Button
                variant="outline"
                size="sm"
                disabled={running || switchTo.pending}
                aria-label={`Agent: ${shown}. Change which agent this chat runs as`}
              >
                <Bot />
                <span className="max-w-48 truncate">{shown}</span>
                {switchTo.pending ? <LoaderCircle className="animate-spin" /> : <ChevronsUpDown />}
              </Button>
            </PopoverTrigger>
          </TooltipTrigger>
          <TooltipContent side="top">
            Pick the agent before your first message; the chat keeps it after that.
          </TooltipContent>
        </Tooltip>
        <PopoverContent align="start" className="w-80 p-0">
          <Command defaultValue={agentId ?? DEFAULT_VALUE}>
            <CommandInput placeholder="Search agents…" />
            {switchTo.error !== null && (
              <p role="alert" className="px-3 pt-2 text-xs text-pretty text-destructive">
                Couldn&apos;t switch the agent: {switchTo.error}
              </p>
            )}
            <CommandList>
              {agents.isPending && <p className="py-4 text-center text-sm text-muted-foreground">Loading agents…</p>}
              {agents.isError && (
                <p role="alert" className="px-3 py-4 text-center text-sm text-pretty text-destructive">
                  Couldn&apos;t load your agents: {agents.error.message}
                </p>
              )}
              <CommandEmpty>No agent matches.</CommandEmpty>
              <CommandGroup>
                <CommandItem
                  value={DEFAULT_VALUE}
                  keywords={["default", "built in"]}
                  data-checked={agentId === null}
                  onSelect={select}
                >
                  <AgentRow name="Default agent" description="Built-in: every tool, skill and server" />
                </CommandItem>
                {agents.data?.map((agent) => (
                  <CommandItem
                    key={agent.id}
                    value={agent.id}
                    keywords={[agent.name, agent.description]}
                    data-checked={agent.id === agentId}
                    onSelect={select}
                  >
                    <AgentRow
                      name={agent.name}
                      description={`${agent.tools.length} tool${agent.tools.length === 1 ? "" : "s"} · ${agent.description || modelNameFor(agent.model, models)}`}
                    />
                  </CommandItem>
                ))}
              </CommandGroup>
              <CommandSeparator />
              <CommandGroup>
                <CommandItem value="__manage__" keywords={["manage", "create", "new"]} onSelect={() => router.push("/agents")}>
                  {agents.data?.length ? <Settings2 /> : <Plus />}
                  {agents.data?.length ? "Manage agents" : "Create an agent"}
                </CommandItem>
              </CommandGroup>
            </CommandList>
          </Command>
        </PopoverContent>
      </Popover>
      {tools && (
        <span className="truncate text-muted-foreground">
          {tools.length === 0 ? "No tools: it can only talk" : `Can use ${tools.join(", ")}`}
        </span>
      )}
    </div>
  );
}

// One picker row: the agent's name, and below it what it does.
function AgentRow({ name, description }: { name: string; description: string }) {
  return (
    <div className="min-w-0 flex-1">
      <p className="truncate font-medium">{name}</p>
      <p className="truncate text-xs text-muted-foreground">{description}</p>
    </div>
  );
}

/** The chat header's note of which agent the chat runs as; a deleted one says so, with what to do. */
export function AgentLabel({ name, deleted }: { name: string | null; deleted: boolean }) {
  const text = name ?? "Default agent";
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span
          tabIndex={0}
          className={
            deleted
              ? "flex shrink-0 items-center gap-1 border border-destructive/60 px-1.5 py-0.5 font-mono text-[10.5px] tracking-[0.06em] text-destructive uppercase"
              : "flex shrink-0 items-center gap-1 border border-input px-1.5 py-0.5 font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase"
          }
        >
          <Bot className="size-3" />
          <span className="max-w-40 truncate normal-case">{text}</span>
          {deleted && " · deleted"}
        </span>
      </TooltipTrigger>
      <TooltipContent side="bottom">
        {deleted
          ? "This chat's agent was deleted, so it can't run any more. Start a new chat to keep going."
          : name
            ? `This chat runs as ${name}: its instructions, and only its tools, skills and servers.`
            : "This chat runs as the built-in default agent."}
      </TooltipContent>
    </Tooltip>
  );
}

/** In place of the composer when the chat's agent was deleted: why nothing can be sent, and a way on. */
export function AgentDeletedFooter({ name }: { name: string | null }) {
  return (
    <div className="flex items-center justify-between gap-3 border px-3 py-2 text-sm">
      <span className="text-pretty text-muted-foreground">
        This chat&apos;s agent{name ? ` (${name})` : ""} was deleted, so it can&apos;t run any more. You can still read
        it.
      </span>
      {/* A column, so a failed New chat says why under the button rather than beside it. */}
      <div className="flex shrink-0 flex-col items-end gap-1 text-right">
        <NewSessionButton />
      </div>
    </div>
  );
}
