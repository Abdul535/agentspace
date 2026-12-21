"use client";

import { CircleAlert, Copy, FilePlus2, Loader2, Sparkles } from "lucide-react";
import { useId, useState } from "react";

import type { AgentOrigin, AgentValues } from "@/components/agents/agent-form";
import { modelNameFor } from "@/components/chat/model-list";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { Agent, DefaultAgent } from "@/lib/api/client";
import { useDraftAgent, useModels } from "@/lib/api/queries";
import { cn } from "@/lib/utils";

// The fewest characters the server drafts from; shorter says too little to pick tools for.
const MIN_DESCRIPTION = 10;

// The three ways to start, as the dialog's choices.
const STARTS: { key: AgentOrigin; title: string; help: string; icon: typeof Sparkles }[] = [
  {
    key: "describe",
    title: "Describe it",
    help: "Say what it should do. A model drafts the instructions and picks only the access the work needs.",
    icon: Sparkles,
  },
  { key: "blank", title: "Start blank", help: "Write it yourself, starting with no access at all.", icon: FilePlus2 },
  { key: "duplicate", title: "Duplicate an agent", help: "Copy one you have, or the default agent.", icon: Copy },
];

// An empty agent: no instructions and no access (deny by default, ADR-059 §1).
export function blankAgent(model: string): AgentValues {
  return { name: "", description: "", instructions: "", model, tools: [], skills: [], mcp_servers: [] };
}

// A copy of an agent (or of the default one) as new form values, named so it doesn't clash.
export function copyOf(source: Agent | DefaultAgent): AgentValues {
  return {
    name: `${source.name} copy`.slice(0, 60),
    description: source.description,
    instructions: source.instructions,
    model: source.model,
    tools: [...source.tools],
    skills: "skills" in source ? [...source.skills] : [],
    mcp_servers: "mcp_servers" in source ? [...source.mcp_servers] : [],
  };
}

// "New agent": three ways to start. Each ends in the agent form, filled in, for the user to review and save.
export function NewAgentDialog({
  open,
  onOpenChange,
  agents,
  defaultAgent,
  onStart,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  agents: Agent[];
  defaultAgent: DefaultAgent | undefined;
  onStart: (values: AgentValues, origin: AgentOrigin) => void;
}) {
  const id = useId();
  const [start, setStart] = useState<AgentOrigin>("describe");
  const [description, setDescription] = useState("");
  const [sourceId, setSourceId] = useState<string>("default");
  const draft = useDraftAgent();
  const models = useModels().data?.models;
  const model = defaultAgent?.model ?? "";
  const sources: { id: string; agent: Agent | DefaultAgent }[] = [
    ...(defaultAgent ? [{ id: "default", agent: defaultAgent }] : []),
    ...agents.map((a) => ({ id: a.id, agent: a })),
  ];
  const source = sources.find((s) => s.id === sourceId)?.agent;

  const tooShort = description.trim().length < MIN_DESCRIPTION;
  const blocked =
    start === "describe"
      ? draft.isPending
        ? "Drafting…"
        : tooShort
          ? `Describe the work in at least ${MIN_DESCRIPTION} characters`
          : null
      : start === "duplicate" && !source
        ? "Pick the agent to copy"
        : null;

  function go() {
    if (blocked) return;
    if (start === "blank") return onStart(blankAgent(model), "blank");
    if (start === "duplicate" && source) return onStart(copyOf(source), "duplicate");
    draft.mutate(description.trim(), {
      onSuccess: (drafted) => onStart({ ...drafted, model }, "describe"),
    });
  }

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        // A draft being written keeps the dialog open, so its result has somewhere to land.
        if (draft.isPending) return;
        onOpenChange(next);
      }}
    >
      <DialogContent className="sm:max-w-xl">
        <DialogHeader>
          <DialogTitle>New agent</DialogTitle>
          <DialogDescription>Every way ends in the same form, so you can check it before it&apos;s saved.</DialogDescription>
        </DialogHeader>

        <div role="radiogroup" aria-label="How to start" className="grid gap-2 sm:grid-cols-3">
          {STARTS.map(({ key, title, help, icon: Icon }) => (
            <button
              key={key}
              type="button"
              role="radio"
              aria-checked={start === key}
              disabled={draft.isPending}
              onClick={() => setStart(key)}
              className={cn(
                "flex flex-col items-start gap-1 border p-3 text-left transition-colors hover:bg-accent focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none disabled:opacity-60",
                start === key ? "border-primary bg-accent shadow-[inset_2px_0_0_var(--primary)]" : "border-border",
              )}
            >
              <span className="flex items-center gap-1.5 text-sm font-semibold">
                <Icon className="size-4" strokeWidth={1.75} />
                {title}
              </span>
              <span className="text-xs text-pretty text-muted-foreground">{help}</span>
            </button>
          ))}
        </div>

        {start === "describe" && (
          <div className="flex flex-col gap-1.5">
            <Label htmlFor={`${id}-describe`}>What should it do?</Label>
            <Textarea
              id={`${id}-describe`}
              value={description}
              rows={4}
              maxLength={2000}
              readOnly={draft.isPending}
              placeholder="Reads our CHANGELOG.md and writes short release notes for users, grouped by what they notice. It should never change files."
              onChange={(event) => setDescription(event.target.value)}
            />
            {draft.isPending ? (
              <p role="status" className="flex items-center gap-2 text-xs text-muted-foreground">
                <Loader2 className="size-3.5 animate-spin" />
                Drafting with {model ? modelNameFor(model, models) : "the default model"}… usually 5–20 seconds. Billed
                to your own key.
              </p>
            ) : (
              <p className="text-xs text-muted-foreground">
                Mention what it reads, writes or calls. It gets nothing you don&apos;t mention.
              </p>
            )}
            {draft.isError && (
              <p role="alert" className="flex items-start gap-1.5 text-sm text-pretty text-destructive">
                <CircleAlert className="mt-0.5 size-4 shrink-0" />
                <span>Couldn&apos;t draft the agent: {draft.error.message}</span>
              </p>
            )}
          </div>
        )}

        {start === "blank" && (
          <p className="border px-3 py-2 text-sm text-pretty text-muted-foreground">
            Opens an empty form: you write its instructions and tick each tool, skill and server it may use. Until you
            tick something, it can only talk.
          </p>
        )}

        {start === "duplicate" && (
          <div role="radiogroup" aria-label="Agent to copy" className="flex max-h-60 flex-col overflow-y-auto border">
            {sources.map(({ id: key, agent }) => (
              <button
                key={key}
                type="button"
                role="radio"
                aria-checked={sourceId === key}
                onClick={() => setSourceId(key)}
                className={cn(
                  "flex flex-col items-start border-b px-3 py-2 text-left last:border-b-0 hover:bg-accent",
                  sourceId === key && "bg-accent shadow-[inset_2px_0_0_var(--primary)]",
                )}
              >
                <span className="text-sm font-semibold">{agent.name}</span>
                <span className="line-clamp-1 text-xs text-muted-foreground">
                  {agent.description || "No description"} · {agent.tools.length} tool{agent.tools.length === 1 ? "" : "s"}
                </span>
              </button>
            ))}
          </div>
        )}

        <DialogFooter>
          <Button variant="ghost" disabled={draft.isPending} onClick={() => onOpenChange(false)}>
            Cancel
          </Button>
          <Tooltip>
            <TooltipTrigger asChild>
              <span tabIndex={blocked ? 0 : undefined}>
                <Button disabled={blocked !== null} onClick={go}>
                  {draft.isPending && <Loader2 className="animate-spin" data-icon="inline-start" />}
                  {start === "describe" ? (draft.isPending ? "Drafting…" : "Draft agent") : start === "blank" ? "Start blank" : "Duplicate"}
                </Button>
              </span>
            </TooltipTrigger>
            <TooltipContent side="top">{blocked ?? "Opens the form to review before saving"}</TooltipContent>
          </Tooltip>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
