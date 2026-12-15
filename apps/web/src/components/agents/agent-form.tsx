"use client";

import { ChevronsUpDown, CircleAlert, Loader2, RotateCw, Sparkles } from "lucide-react";
import Link from "next/link";
import { type FormEvent, useId, useState } from "react";

import { Button } from "@/components/ui/button";
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from "@/components/ui/command";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Textarea } from "@/components/ui/textarea";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { Agent, AgentOptions } from "@/lib/api/client";
import { useAgentOptions, useCreateAgent, useModels, useUpdateAgent } from "@/lib/api/queries";
import { cn } from "@/lib/utils";

// The server's limits (ADR-059 §1), checked here too so the form says what's wrong before saving.
export const AGENT_LIMITS = { name: 60, description: 200, instructions: 20_000 };

// What the form edits: an agent's fields, from a saved agent, a draft, a copy or nothing.
export type AgentValues = {
  name: string;
  description: string;
  instructions: string;
  model: string;
  tools: string[];
  skills: string[];
  mcp_servers: string[];
};

// How a new agent's form was filled, so it can say what to check before saving.
export type AgentOrigin = "describe" | "blank" | "duplicate";

const ORIGIN_NOTE: Record<AgentOrigin, string> = {
  describe: "Drafted from your description. Read the instructions and check the access it picked before saving.",
  blank: "Starts with no access at all. Write its instructions, then tick only what the work needs.",
  duplicate: "A copy. Rename it, then change what should differ.",
};

// Make or edit an agent: its name, description, model and instructions, and what it may use (least privilege).
export function AgentForm({
  agent,
  initial,
  origin,
  onDone,
}: {
  /** The saved agent being edited; none for a new one. */
  agent?: Agent;
  initial: AgentValues;
  origin?: AgentOrigin;
  onDone: () => void;
}) {
  const id = useId();
  const [values, setValues] = useState<AgentValues>(initial);
  const [tried, setTried] = useState(false);
  const options = useAgentOptions();
  const create = useCreateAgent();
  const update = useUpdateAgent();
  const save = agent ? update : create;

  const problems = {
    name: values.name.trim() ? null : "Give it a name.",
    instructions: values.instructions.trim() ? null : "Write what it should do: these are its instructions.",
    model: values.model.trim() ? null : "Pick a model.",
  };
  const valid = !problems.name && !problems.instructions && !problems.model;
  const set = (change: Partial<AgentValues>) => setValues((current) => ({ ...current, ...change }));
  // A 409 from a stale version: the page has the newer one after a refetch.
  const conflict = update.isError && update.error.message.includes("changed somewhere else");

  function submit(event: FormEvent) {
    event.preventDefault();
    setTried(true);
    if (!valid || save.isPending) return;
    const body = { ...values, name: values.name.trim(), description: values.description.trim() };
    if (agent) update.mutate({ id: agent.id, change: { ...body, version: agent.version } }, { onSuccess: onDone });
    else create.mutate(body, { onSuccess: onDone });
  }

  return (
    <form onSubmit={submit} className="flex flex-col gap-5 border bg-card p-4" aria-label={agent ? `Edit ${agent.name}` : "New agent"}>
      {origin && (
        <p className="flex items-start gap-2 border-l-2 border-primary bg-muted px-3 py-2 text-sm text-pretty">
          {origin === "describe" && <Sparkles className="mt-0.5 size-4 shrink-0 text-link" strokeWidth={1.75} />}
          {ORIGIN_NOTE[origin]}
        </p>
      )}

      <div className="grid gap-4 sm:grid-cols-2">
        <div className="flex flex-col gap-1.5">
          <Label htmlFor={`${id}-name`}>Name</Label>
          <Input
            id={`${id}-name`}
            value={values.name}
            maxLength={AGENT_LIMITS.name}
            placeholder="Release notes writer"
            aria-invalid={tried && !!problems.name}
            onChange={(event) => set({ name: event.target.value })}
          />
          <FieldHint problem={tried ? problems.name : null} hint="Shown in the agent picker and the chat header." />
        </div>
        <div className="flex flex-col gap-1.5">
          <Label htmlFor={`${id}-model`}>Default model</Label>
          <ModelField id={`${id}-model`} value={values.model} onChange={(model) => set({ model })} />
          <FieldHint problem={tried ? problems.model : null} hint="New chats start with it; each chat can switch." />
        </div>
      </div>

      <div className="flex flex-col gap-1.5">
        <Label htmlFor={`${id}-description`}>Description</Label>
        <Input
          id={`${id}-description`}
          value={values.description}
          maxLength={AGENT_LIMITS.description}
          placeholder="Turns the changelog into release notes for users."
          onChange={(event) => set({ description: event.target.value })}
        />
        <FieldHint hint="One line, shown in the picker." />
      </div>

      <div className="flex flex-col gap-1.5">
        <Label htmlFor={`${id}-instructions`}>Instructions</Label>
        <Textarea
          id={`${id}-instructions`}
          value={values.instructions}
          maxLength={AGENT_LIMITS.instructions}
          rows={8}
          placeholder="You write release notes. Read CHANGELOG.md, group the changes by what users notice, and…"
          className="max-h-96 text-sm"
          aria-invalid={tried && !!problems.instructions}
          onChange={(event) => set({ instructions: event.target.value })}
        />
        <FieldHint
          problem={tried ? problems.instructions : null}
          hint="Its system prompt. The list of its tools, the rules and the workspace are added on every run."
        />
      </div>

      <AccessFields values={values} options={options} onChange={set} />

      {save.isError && (
        <div role="alert" className="flex items-start justify-between gap-3 text-sm text-destructive">
          <span className="flex items-start gap-1.5">
            <CircleAlert className="mt-0.5 size-4 shrink-0" />
            {save.error.message}
          </span>
          {conflict && (
            <Button type="button" size="sm" variant="outline" onClick={onDone}>
              <RotateCw data-icon="inline-start" />
              Reload
            </Button>
          )}
        </div>
      )}

      <div className="flex justify-end gap-2">
        <Button type="button" variant="ghost" onClick={onDone} disabled={save.isPending}>
          Cancel
        </Button>
        <Tooltip>
          <TooltipTrigger asChild>
            <span tabIndex={save.isPending ? 0 : undefined}>
              <Button type="submit" disabled={save.isPending}>
                {save.isPending && <Loader2 className="animate-spin" data-icon="inline-start" />}
                {save.isPending ? "Saving…" : agent ? "Save changes" : "Save agent"}
              </Button>
            </span>
          </TooltipTrigger>
          <TooltipContent side="top">
            {save.isPending
              ? "Saving your agent…"
              : tried && !valid
                ? "Fix the fields marked in red first"
                : agent
                  ? `Save as version ${agent.version + 1}; its chats use it from their next message`
                  : "Save it, then pick it in a new chat"}
          </TooltipContent>
        </Tooltip>
      </div>
    </form>
  );
}

// The three allow-lists as checkboxes: tools, skills and MCP servers. Nothing ticked means none.
function AccessFields({
  values,
  options,
  onChange,
}: {
  values: AgentValues;
  options: ReturnType<typeof useAgentOptions>;
  onChange: (change: Partial<AgentValues>) => void;
}) {
  const toggle = (list: string[], item: string, on: boolean) => (on ? [...list, item] : list.filter((x) => x !== item));

  return (
    <section className="flex flex-col gap-3" aria-labelledby="agent-access">
      <div className="flex flex-col gap-0.5 border-b pb-1.5">
        <h3 id="agent-access" className="text-xs font-bold">
          Access
        </h3>
        <p className="text-xs text-pretty text-muted-foreground">
          The agent gets only what is ticked; the model never even sees the rest, and a call to anything else is refused.
          Tick only what the work needs.
        </p>
      </div>
      {options.isPending && <p className="text-sm text-muted-foreground">Loading what it can use…</p>}
      {options.isError && (
        <p role="alert" className="flex items-center gap-2 text-sm text-destructive">
          <CircleAlert className="size-4 shrink-0" />
          Can&apos;t load the tools, skills and servers: {options.error.message}
          <Button type="button" size="sm" variant="outline" onClick={() => void options.refetch()}>
            Retry
          </Button>
        </p>
      )}
      {options.data && (
        <div className="grid gap-4 md:grid-cols-3">
          <CheckGroup
            label="Tools"
            empty="No tools."
            items={options.data.tools.map((t) => ({
              id: t.name,
              label: t.name,
              hint: t.description,
              off: t.available ? null : (t.unavailable_reason ?? "Off on this server."),
            }))}
            checked={values.tools}
            onToggle={(item, on) => onChange({ tools: toggle(values.tools, item, on) })}
            mono
          />
          <CheckGroup
            label="Skills"
            empty={
              <>
                No skills installed. See <Link href="/skills" className="text-link underline">Skills</Link>.
              </>
            }
            items={options.data.skills.map((s) => ({ id: s.name, label: s.name, hint: s.description, off: null }))}
            checked={values.skills}
            onToggle={(item, on) => onChange({ skills: toggle(values.skills, item, on) })}
            mono
          />
          <CheckGroup
            label="MCP servers"
            empty={
              <>
                No MCP servers yet. Add one on the <Link href="/mcp" className="text-link underline">MCP page</Link>.
              </>
            }
            items={options.data.mcp_servers.map((s) => ({
              id: s.id,
              label: s.name,
              hint: null,
              off: serverOff(options.data, s.enabled),
            }))}
            checked={values.mcp_servers}
            onToggle={(item, on) => onChange({ mcp_servers: toggle(values.mcp_servers, item, on) })}
            mono
          />
        </div>
      )}
    </section>
  );
}

// Why a granted server would join no run right now, or null when it would.
function serverOff(options: AgentOptions, enabled: boolean): string | null {
  if (!options.mcp_enabled) return "MCP is off on this server, so no server joins a run.";
  return enabled ? null : "Turned off on the MCP page: it joins no run until it's turned on.";
}

// One allow-list: a labelled column of checkboxes, each with a one-line hint, and a note when there is nothing.
function CheckGroup({
  label,
  empty,
  items,
  checked,
  onToggle,
  mono = false,
}: {
  label: string;
  empty: React.ReactNode;
  items: { id: string; label: string; hint: string | null; off: string | null }[];
  checked: string[];
  onToggle: (id: string, on: boolean) => void;
  mono?: boolean;
}) {
  const count = items.filter((i) => checked.includes(i.id)).length;
  return (
    <fieldset className="flex min-w-0 flex-col gap-1.5">
      <legend className="mb-1.5 flex w-full items-baseline justify-between font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
        {label}
        <span className="tabular-nums">
          {count} of {items.length}
        </span>
      </legend>
      {items.length === 0 && <p className="text-xs text-pretty text-muted-foreground">{empty}</p>}
      {items.map((item) => {
        const on = checked.includes(item.id);
        const row = (
          <label
            className={cn(
              "flex cursor-pointer items-start gap-2 border px-2 py-1.5 text-xs transition-colors hover:bg-accent",
              on ? "border-primary/60 bg-accent" : "border-border",
            )}
          >
            <input
              type="checkbox"
              className="mt-0.5"
              checked={on}
              onChange={(event) => onToggle(item.id, event.target.checked)}
            />
            <span className="flex min-w-0 flex-col">
              <span className={cn("truncate font-semibold", mono && "font-mono")}>{item.label}</span>
              {item.hint && <span className="line-clamp-2 text-muted-foreground">{item.hint}</span>}
              {item.off && <span className="text-muted-foreground italic">{item.off}</span>}
            </span>
          </label>
        );
        return <div key={item.id}>{row}</div>;
      })}
    </fieldset>
  );
}

// The agent's default model: a searchable list from the catalog, or a text field when the catalog can't be read.
function ModelField({ id, value, onChange }: { id: string; value: string; onChange: (model: string) => void }) {
  const [open, setOpen] = useState(false);
  const catalog = useModels();
  if (catalog.isError) {
    return (
      <Input
        id={id}
        value={value}
        placeholder="anthropic/claude-sonnet-5.5"
        className="font-mono"
        onChange={(event) => onChange(event.target.value)}
      />
    );
  }
  const models = catalog.data?.models ?? [];
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button id={id} type="button" variant="outline" className="justify-between font-mono font-normal">
          <span className="truncate">{value || "Pick a model"}</span>
          <ChevronsUpDown />
        </Button>
      </PopoverTrigger>
      <PopoverContent align="start" className="w-96 p-0">
        <Command defaultValue={value}>
          <CommandInput placeholder="Search models…" />
          <CommandList>
            {catalog.isPending && <p className="py-6 text-center text-sm text-muted-foreground">Loading models…</p>}
            {catalog.isSuccess && <CommandEmpty>No model matches.</CommandEmpty>}
            <CommandGroup>
              {models.map((m) => (
                <CommandItem
                  key={m.id}
                  value={m.id}
                  keywords={[m.name]}
                  data-checked={m.id === value}
                  onSelect={(picked) => {
                    onChange(picked);
                    setOpen(false);
                  }}
                >
                  <div className="min-w-0 flex-1">
                    <p className="truncate">{m.name}</p>
                    <p className="truncate font-mono text-xs text-muted-foreground">{m.id}</p>
                  </div>
                </CommandItem>
              ))}
            </CommandGroup>
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  );
}

// A field's problem in red, or its hint when there is none.
function FieldHint({ problem, hint }: { problem?: string | null; hint: string }) {
  return <p className={problem ? "text-xs text-destructive" : "text-xs text-muted-foreground"}>{problem ?? hint}</p>;
}
