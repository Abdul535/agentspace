"use client";

import { Bot, Copy, Loader2, MessageSquarePlus, Pencil, Plus, Trash2 } from "lucide-react";
import { useRouter } from "next/navigation";
import { useState } from "react";

import { AgentForm, type AgentOrigin, type AgentValues } from "@/components/agents/agent-form";
import { NewAgentDialog, copyOf } from "@/components/agents/new-agent-dialog";
import { modelNameFor } from "@/components/chat/model-list";
import { LoadError } from "@/components/load-error";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { FINISH_OPEN_EDIT, Waits } from "@/components/unsaved-changes";
import type { Agent, DefaultAgent } from "@/lib/api/client";
import { useAgents, useCreateSession, useDefaultAgent, useDeleteAgent, useModels } from "@/lib/api/queries";

// What the page is editing: nothing, a saved agent, or a new one with its starting values.
type Editing = null | { kind: "edit"; id: string } | { kind: "new"; values: AgentValues; origin: AgentOrigin };

// The agents page (ADR-059): the built-in default, then the user's own agents, made, edited, copied and deleted here.
export function Agents() {
  const agents = useAgents();
  const defaultAgent = useDefaultAgent();
  const models = useModels().data?.models;
  const [editing, setEditing] = useState<Editing>(null);
  // Whether the open form has changes it hasn't saved; opening another one waits until it's saved or cancelled.
  const [dirty, setDirty] = useState(false);
  const [dialog, setDialog] = useState(false);
  // A form still on the page: an edited agent deleted in another tab takes its form (and its block) with it.
  const formOpen =
    editing?.kind === "new" || (editing?.kind === "edit" && (agents.data ?? []).some((a) => a.id === editing.id));
  const waits = formOpen && dirty ? FINISH_OPEN_EDIT : null;

  // Opens a form (or closes it, with null). A drafted agent counts as unsaved from the start: it took a model call.
  function open(next: Editing) {
    setEditing(next);
    setDirty(next?.kind === "new" && next.origin === "describe");
  }

  function startNew(values: AgentValues, origin: AgentOrigin) {
    setDialog(false);
    open({ kind: "new", values, origin });
    window.scrollTo({ top: 0, behavior: "smooth" });
  }

  return (
    <div className="mx-auto flex w-full max-w-4xl flex-col gap-6 p-6">
      <header className="flex items-start justify-between gap-4">
        <div className="flex flex-col gap-1">
          <h1 className="text-xl font-semibold tracking-tight text-balance">Agents</h1>
          <p className="text-sm text-pretty text-muted-foreground">
            An agent is a set of instructions plus the tools, skills and MCP servers it may use, and nothing else. Pick
            one in a new chat before its first message; the chat keeps it after that.
          </p>
        </div>
        {editing?.kind !== "new" && (
          <Waits reason={waits}>
            <Button onClick={() => setDialog(true)} disabled={waits !== null}>
              <Plus data-icon="inline-start" />
              New agent
            </Button>
          </Waits>
        )}
      </header>

      {editing?.kind === "new" && (
        // Keyed by the start, so a second "new" replaces the form instead of keeping the first one's typing.
        <AgentForm
          key={`${editing.origin}-${editing.values.name}`}
          initial={editing.values}
          origin={editing.origin}
          onDirtyChange={setDirty}
          onDone={() => open(null)}
        />
      )}

      {defaultAgent.data && (
        <DefaultCard
          agent={defaultAgent.data}
          modelName={modelNameFor(defaultAgent.data.model, models)}
          waits={waits}
          onDuplicate={() => startNew(copyOf(defaultAgent.data), "duplicate")}
        />
      )}

      {agents.isPending && (
        <div className="flex flex-col gap-3" aria-label="Loading agents">
          <Skeleton className="h-24 w-full" />
          <Skeleton className="h-24 w-full" />
        </div>
      )}
      {agents.isError && (
        <LoadError
          what="your agents"
          error={agents.error}
          onRetry={() => void agents.refetch()}
          retrying={agents.isFetching}
        />
      )}
      {agents.isSuccess && agents.data.length === 0 && editing?.kind !== "new" && (
        <div className="flex flex-col items-center gap-3 border border-dashed px-6 py-10 text-center">
          <Bot className="size-6 text-muted-foreground" strokeWidth={1.5} />
          <div className="flex flex-col gap-1">
            <p className="text-sm font-semibold">No agents of your own yet</p>
            <p className="max-w-md text-sm text-pretty text-muted-foreground">
              Describe the job, like &ldquo;reads the changelog and writes release notes, never changes files&rdquo;, and
              a model drafts an agent with only the tools that job needs.
            </p>
          </div>
          <Button onClick={() => setDialog(true)}>
            <Plus data-icon="inline-start" />
            Make your first agent
          </Button>
        </div>
      )}
      {agents.isSuccess && agents.data.length > 0 && (
        <ul className="flex flex-col gap-3">
          {agents.data.map((agent) =>
            editing?.kind === "edit" && editing.id === agent.id ? (
              <li key={agent.id}>
                <AgentForm agent={agent} initial={valuesOf(agent)} onDirtyChange={setDirty} onDone={() => open(null)} />
              </li>
            ) : (
              <AgentCard
                key={agent.id}
                agent={agent}
                modelName={modelNameFor(agent.model, models)}
                waits={waits}
                onEdit={() => open({ kind: "edit", id: agent.id })}
                onDuplicate={() => startNew(copyOf(agent), "duplicate")}
              />
            ),
          )}
        </ul>
      )}

      <NewAgentDialog
        open={dialog}
        onOpenChange={setDialog}
        agents={agents.data ?? []}
        defaultAgent={defaultAgent.data}
        onStart={startNew}
      />
    </div>
  );
}

// A saved agent's fields, as the form edits them.
function valuesOf(agent: Agent): AgentValues {
  const { name, description, instructions, model, tools, skills, mcp_servers } = agent;
  return { name, description, instructions, model, tools, skills, mcp_servers };
}

// A small mono label, as DESIGN.md names metadata.
function Meta({ children }: { children: React.ReactNode }) {
  return (
    <span className="font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase tabular-nums">
      {children}
    </span>
  );
}

// What an agent may use, as chips: each tool, then how many skills and servers.
function Access({ tools, skills, servers }: { tools: string[]; skills: number | null; servers: number | null }) {
  return (
    <span className="mt-1 flex flex-wrap gap-1">
      {tools.length === 0 && <span className="text-xs text-muted-foreground">No tools: it can only talk.</span>}
      {tools.map((tool) => (
        <span key={tool} className="border border-input px-1.5 py-0.5 font-mono text-[10.5px]">
          {tool}
        </span>
      ))}
      {skills !== null && skills > 0 && (
        <span className="border border-input px-1.5 py-0.5 font-mono text-[10.5px]">
          {skills} skill{skills === 1 ? "" : "s"}
        </span>
      )}
      {servers !== null && servers > 0 && (
        <span className="border border-input px-1.5 py-0.5 font-mono text-[10.5px]">
          {servers} MCP server{servers === 1 ? "" : "s"}
        </span>
      )}
    </span>
  );
}

// The built-in agent: read-only, but it can be copied to start from.
function DefaultCard({
  agent,
  modelName,
  waits,
  onDuplicate,
}: {
  agent: DefaultAgent;
  modelName: string;
  /** Why Duplicate can't open a form now (another one has unsaved changes), or null. */
  waits: string | null;
  onDuplicate: () => void;
}) {
  return (
    <section className="flex items-start justify-between gap-3 border bg-card p-4" aria-label="Default agent">
      <div className="flex min-w-0 flex-col gap-0.5">
        <span className="flex flex-wrap items-baseline gap-2">
          <span className="text-sm font-semibold">{agent.name}</span>
          <Meta>Built-in · {modelName}</Meta>
        </span>
        <span className="text-sm text-pretty text-muted-foreground">
          {agent.description} New chats use it unless you pick another.
        </span>
        <Access tools={agent.tools} skills={null} servers={null} />
      </div>
      <Waits reason={waits}>
        <Button
          variant="ghost"
          size="sm"
          onClick={onDuplicate}
          disabled={waits !== null}
          aria-label="Duplicate the default agent"
        >
          <Copy data-icon="inline-start" />
          Duplicate
        </Button>
      </Waits>
    </section>
  );
}

// One saved agent: name, description, model and access, with a new chat as it, edit, duplicate and delete.
function AgentCard({
  agent,
  modelName,
  waits,
  onEdit,
  onDuplicate,
}: {
  agent: Agent;
  modelName: string;
  /** Why Edit and Duplicate can't open a form now (another one has unsaved changes), or null. */
  waits: string | null;
  onEdit: () => void;
  onDuplicate: () => void;
}) {
  const router = useRouter();
  const remove = useDeleteAgent();
  // A chat made with the agent set runs as it from its first message (ADR-059).
  const newChat = useCreateSession({ opensEmpty: true });
  const [confirming, setConfirming] = useState(false);

  return (
    <li className="flex flex-col border bg-card">
      <div className="flex items-start justify-between gap-3 p-4">
        <div className="flex min-w-0 flex-col gap-0.5">
          <span className="flex flex-wrap items-baseline gap-2">
            <span className="text-sm font-semibold text-link">{agent.name}</span>
            <Meta>
              v{agent.version} · {modelName} · {agent.chats} chat{agent.chats === 1 ? "" : "s"}
            </Meta>
          </span>
          {agent.description && <span className="text-sm text-pretty text-muted-foreground">{agent.description}</span>}
          <Access tools={agent.tools} skills={agent.skills.length} servers={agent.mcp_servers.length} />
        </div>
        <div className="flex shrink-0 gap-1">
          <Tooltip>
            {/* A span keeps the tooltip working while the button is disabled for the pending start. */}
            <TooltipTrigger asChild>
              <span tabIndex={newChat.isPending ? 0 : undefined}>
                <Button
                  variant="outline"
                  size="sm"
                  disabled={newChat.isPending}
                  onClick={() =>
                    newChat.mutate(agent.id, { onSuccess: (session) => router.push(`/sessions/${session.id}`) })
                  }
                  aria-label={`New chat with ${agent.name}`}
                >
                  {newChat.isPending ? (
                    <Loader2 className="animate-spin" data-icon="inline-start" />
                  ) : (
                    <MessageSquarePlus data-icon="inline-start" />
                  )}
                  {newChat.isPending ? "Opening…" : "New chat"}
                </Button>
              </span>
            </TooltipTrigger>
            <TooltipContent side="top">
              {newChat.isPending ? "Opening a new chat…" : `Start a chat that runs as ${agent.name}`}
            </TooltipContent>
          </Tooltip>
          <Waits reason={waits}>
            <Button variant="ghost" size="sm" onClick={onEdit} disabled={waits !== null} aria-label={`Edit ${agent.name}`}>
              <Pencil data-icon="inline-start" />
              Edit
            </Button>
          </Waits>
          <Waits reason={waits}>
            <Button
              variant="ghost"
              size="sm"
              onClick={onDuplicate}
              disabled={waits !== null}
              aria-label={`Duplicate ${agent.name}`}
            >
              <Copy data-icon="inline-start" />
              Duplicate
            </Button>
          </Waits>
          {!confirming && (
            <Button
              variant="ghost"
              size="sm"
              className="text-destructive"
              onClick={() => {
                remove.reset();
                setConfirming(true);
              }}
              aria-label={`Delete ${agent.name}`}
            >
              <Trash2 data-icon="inline-start" />
              Delete
            </Button>
          )}
        </div>
      </div>
      {newChat.isError && (
        <p role="alert" className="border-t px-4 py-2 text-sm text-pretty text-destructive">
          Couldn&apos;t start a chat with {agent.name}: {newChat.error.message}
        </p>
      )}
      {confirming && (
        <div className="flex items-center justify-end gap-2 border-t p-3">
          <span className="mr-auto text-xs text-pretty text-muted-foreground">
            Delete {agent.name}?{" "}
            {agent.chats > 0
              ? `Its ${agent.chats} chat${agent.chats === 1 ? "" : "s"} stay readable but can't run again.`
              : "No chat uses it."}
          </span>
          <Button variant="ghost" size="sm" onClick={() => setConfirming(false)} disabled={remove.isPending}>
            Cancel
          </Button>
          <Button variant="destructive" size="sm" disabled={remove.isPending} onClick={() => remove.mutate(agent.id)}>
            {remove.isPending && <Loader2 className="animate-spin" data-icon="inline-start" />}
            Delete agent
          </Button>
        </div>
      )}
      {remove.isError && (
        <p role="alert" className="border-t px-4 py-2 text-sm text-destructive">
          Couldn&apos;t delete {agent.name}: {remove.error.message}
        </p>
      )}
    </li>
  );
}
