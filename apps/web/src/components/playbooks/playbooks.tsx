"use client";

import {
  ArrowDown,
  ArrowUp,
  CircleAlert,
  ListChecks,
  Loader2,
  Pencil,
  Play,
  Plus,
  Trash2,
  Workflow,
  X,
} from "lucide-react";
import { useRouter } from "next/navigation";
import { type ReactNode, useState } from "react";

import { LoadError } from "@/components/load-error";
import { RunPlaybookDialog } from "@/components/playbooks/run-dialog";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import { Textarea } from "@/components/ui/textarea";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { DiscardChanges, FINISH_OPEN_EDIT, useUnsavedChanges, Waits } from "@/components/unsaved-changes";
import type { Playbook, PlaybookInput, PlaybookStep } from "@/lib/api/client";
import {
  useArchiveSession,
  useCreatePlaybook,
  useCreateSession,
  useDeletePlaybook,
  usePlaybooks,
  useUpdatePlaybook,
} from "@/lib/api/queries";
import { HttpError, streamPlaybook } from "@/lib/api/stream";
import { TEMPLATE_NAME } from "@/lib/commands";
import { INPUT_NAME, LIMITS, placeholdersIn } from "@/lib/playbooks";
import { useFlip } from "@/lib/use-flip";
import { cn } from "@/lib/utils";

// The built-in tools a step can be limited to; a step limited to tools the chat lacks simply can't use them.
const STEP_TOOLS = ["read", "ls", "grep", "find", "write", "edit", "bash", "web_fetch", "web_search", "todo"];

// The playbooks page (ADR-057): the user's saved multi-step recipes, made, edited, deleted and run from here.
export function Playbooks() {
  const playbooks = usePlaybooks();
  const [editing, setEditing] = useState<"new" | string | null>(null);
  // Whether the open form has changes it hasn't saved; opening another one waits until it's saved or cancelled.
  const [dirty, setDirty] = useState(false);
  const [running, setRunning] = useState<Playbook | null>(null);
  // Closes the run dialog before the chat opens: Next keeps this page mounted, so it would still be open on return.
  const start = useStartInNewChat(() => setRunning(null));
  // A form still on the page: an edited playbook deleted in another tab takes its form (and its block) with it.
  const formOpen = editing === "new" || (playbooks.data ?? []).some((p) => p.id === editing);
  const waits = formOpen && dirty ? FINISH_OPEN_EDIT : null;

  // Opens a form (or closes it, with null); the new one starts with nothing unsaved.
  function open(next: "new" | string | null) {
    setEditing(next);
    setDirty(false);
  }

  return (
    <div className="mx-auto flex w-full max-w-3xl flex-col gap-6 p-6">
      <header className="flex items-start justify-between gap-4">
        <div className="flex flex-col gap-1">
          <h1 className="text-xl font-semibold tracking-tight text-balance">Playbooks</h1>
          <p className="text-sm text-pretty text-muted-foreground">
            Save the steps you repeat. A run sends them to the agent one at a time, each after the last one finished,
            and shows its progress in the chat. Use <span className="font-mono text-foreground">{"{{name}}"}</span> for
            inputs you fill in when you start it.
          </p>
        </div>
        {editing !== "new" && playbooks.isSuccess && playbooks.data.length > 0 && (
          <Waits reason={waits}>
            <Button onClick={() => open("new")} disabled={waits !== null}>
              <Plus data-icon="inline-start" />
              New playbook
            </Button>
          </Waits>
        )}
      </header>

      {editing === "new" && (
        <PlaybookForm all={playbooks.data ?? []} onDirtyChange={setDirty} onDone={() => open(null)} />
      )}

      {playbooks.isPending && (
        <div className="flex flex-col gap-3" aria-label="Loading playbooks">
          <Skeleton className="h-24 w-full" />
          <Skeleton className="h-24 w-full" />
        </div>
      )}
      {playbooks.isError && (
        <LoadError
          what="your playbooks"
          error={playbooks.error}
          onRetry={() => void playbooks.refetch()}
          retrying={playbooks.isFetching}
        />
      )}
      {playbooks.isSuccess && playbooks.data.length === 0 && editing !== "new" && (
        <div className="flex flex-col items-center gap-3 border border-dashed px-6 py-10 text-center">
          <ListChecks className="size-6 text-muted-foreground" strokeWidth={1.5} />
          <div className="flex flex-col gap-1">
            <p className="text-sm font-semibold">No playbooks yet</p>
            <p className="max-w-sm text-sm text-pretty text-muted-foreground">
              A playbook like &ldquo;read the notes on {"{{topic}}"}, summarize them, give it a title&rdquo; runs as three
              steps, in order, with the progress shown in the chat.
            </p>
          </div>
          <Button onClick={() => open("new")}>
            <Plus data-icon="inline-start" />
            Make your first playbook
          </Button>
        </div>
      )}
      {playbooks.isSuccess && playbooks.data.length > 0 && (
        <ul className="flex flex-col gap-3">
          {playbooks.data.map((playbook) =>
            editing === playbook.id ? (
              <li key={playbook.id}>
                <PlaybookForm
                  playbook={playbook}
                  all={playbooks.data}
                  onDirtyChange={setDirty}
                  onDone={() => open(null)}
                />
              </li>
            ) : (
              <PlaybookCard
                key={playbook.id}
                playbook={playbook}
                all={playbooks.data}
                waits={waits}
                onEdit={() => open(playbook.id)}
                onRun={() => setRunning(playbook)}
              />
            ),
          )}
        </ul>
      )}

      <RunPlaybookDialog
        open={running !== null}
        onOpenChange={(open) => !open && setRunning(null)}
        playbook={running ?? undefined}
        inNewChat
        onRun={(playbook, inputs) => start(playbook.id, inputs)}
      />
    </div>
  );
}

// Starts a playbook in a new chat and opens it once the server has queued the run; a refusal throws for the dialog.
// `onStarted` runs just before the chat opens.
function useStartInNewChat(onStarted: () => void) {
  const router = useRouter();
  const create = useCreateSession();
  const archive = useArchiveSession();
  return async (playbookId: string, inputs: Record<string, string>) => {
    const session = await create.mutateAsync();
    const abort = new AbortController();
    try {
      // The first event means the run is queued; the chat then attaches to it. Closing this stream never stops it.
      await streamPlaybook(session.id, playbookId, inputs, abort.signal).next();
    } catch (error) {
      // A refusal (no key, too many runs) means nothing ran: hide the chat it made, so each retry doesn't leave an
      // empty one in the sidebar. A dropped connection is left alone: the run may have started there.
      if (error instanceof HttpError) archive.mutate(session.id);
      throw error;
    } finally {
      abort.abort();
    }
    onStarted();
    router.push(`/sessions/${session.id}`);
  };
}

// One saved playbook: its name, inputs and steps in order, with run, edit and delete.
function PlaybookCard({
  playbook,
  all,
  waits,
  onEdit,
  onRun,
}: {
  playbook: Playbook;
  all: Playbook[];
  /** Why Edit can't open now (another form has unsaved changes), or null. */
  waits: string | null;
  onEdit: () => void;
  onRun: () => void;
}) {
  const remove = useDeletePlaybook();
  const [confirming, setConfirming] = useState(false);
  const nameOf = (id: string) => all.find((p) => p.id === id)?.name ?? "a deleted playbook";

  return (
    <li className="flex flex-col border bg-card">
      <div className="flex items-start justify-between gap-3 p-4 pb-3">
        <div className="flex min-w-0 flex-col gap-0.5">
          <span className="flex flex-wrap items-baseline gap-2">
            <span className="font-mono text-sm font-semibold text-link">{playbook.name}</span>
            <span className="font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase tabular-nums">
              v{playbook.version} · {playbook.steps.length} step{playbook.steps.length === 1 ? "" : "s"}
            </span>
          </span>
          {playbook.description && (
            <span className="text-sm text-pretty text-muted-foreground">{playbook.description}</span>
          )}
          {playbook.inputs.length > 0 && (
            <span className="mt-1 flex flex-wrap gap-1">
              {playbook.inputs.map((input) => (
                <span key={input.name} className="border border-input px-1.5 py-0.5 font-mono text-[10.5px]">
                  {input.name}
                  {input.default == null ? "" : ` = ${input.default}`}
                </span>
              ))}
            </span>
          )}
        </div>
        <div className="flex shrink-0 gap-1">
          <Tooltip>
            <TooltipTrigger asChild>
              <Button variant="outline" size="sm" onClick={onRun} aria-label={`Run ${playbook.name} in a new chat`}>
                <Play data-icon="inline-start" />
                Run
              </Button>
            </TooltipTrigger>
            <TooltipContent side="top">Run it in a new chat</TooltipContent>
          </Tooltip>
          <Waits reason={waits}>
            <Button
              variant="ghost"
              size="sm"
              onClick={onEdit}
              disabled={waits !== null}
              aria-label={`Edit ${playbook.name}`}
            >
              <Pencil data-icon="inline-start" />
              Edit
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
              aria-label={`Delete ${playbook.name}`}
            >
              <Trash2 data-icon="inline-start" />
              Delete
            </Button>
          )}
        </div>
      </div>
      <ol className="border-t">
        {playbook.steps.map((step, index) => (
          <li key={index} className="flex items-baseline gap-3 border-b px-4 py-1.5 text-xs last:border-b-0">
            <span className="w-5 shrink-0 font-mono text-muted-foreground tabular-nums">{index + 1}</span>
            {step.kind === "prompt" ? (
              <>
                <span className="shrink-0 font-semibold">{step.title}</span>
                <span className="min-w-0 truncate text-muted-foreground">{step.prompt}</span>
              </>
            ) : (
              <span className="flex items-center gap-1.5 text-muted-foreground">
                <Workflow className="size-3.5" strokeWidth={1.75} />
                Runs <span className="font-mono text-foreground">{nameOf(step.playbook_id)}</span>
              </span>
            )}
          </li>
        ))}
      </ol>
      {confirming && (
        <div className="flex items-center justify-end gap-2 border-t p-3">
          <span className="mr-auto text-xs text-pretty text-muted-foreground">
            Delete {playbook.name}? Chats that ran it keep their steps.
          </span>
          <Button variant="ghost" size="sm" onClick={() => setConfirming(false)} disabled={remove.isPending}>
            Cancel
          </Button>
          <Button variant="destructive" size="sm" disabled={remove.isPending} onClick={() => remove.mutate(playbook.id)}>
            {remove.isPending && <Loader2 className="animate-spin" data-icon="inline-start" />}
            Delete playbook
          </Button>
        </div>
      )}
      {remove.isError && (
        <p role="alert" className="border-t px-4 py-2 text-sm text-destructive">
          Couldn&apos;t delete {playbook.name}: {remove.error.message}
        </p>
      )}
    </li>
  );
}

// A step being edited: a prompt step's fields, or an embed's target; tools null means "every tool". `key` is the
// form's own, never sent: it lets a step's row, and the focus in it, move with the step when steps are reordered.
type DraftStep = (
  | { kind: "prompt"; title: string; prompt: string; tools: string[] | null }
  | { kind: "playbook"; playbook_id: string }
) & { key: string };
type DraftInput = { name: string; description: string; default: string; hasDefault: boolean };

let lastStepKey = 0;
// A key no other step in the page has.
function newStepKey(): string {
  lastStepKey += 1;
  return `step-${lastStepKey}`;
}

// An empty prompt step, ready to fill in.
function blankStep(): DraftStep {
  return { kind: "prompt", title: "", prompt: "", tools: null, key: newStepKey() };
}

function toDraftStep(step: PlaybookStep): DraftStep {
  return step.kind === "prompt"
    ? { kind: "prompt", title: step.title, prompt: step.prompt, tools: step.tools ?? null, key: newStepKey() }
    : { kind: "playbook", playbook_id: step.playbook_id, key: newStepKey() };
}

function toDraftInput(input: PlaybookInput): DraftInput {
  return {
    name: input.name,
    description: input.description ?? "",
    default: input.default ?? "",
    hasDefault: input.default != null,
  };
}

// What's wrong with the form as a whole, field by field; empty when the API should take it.
function problemsOf(name: string, description: string, inputs: DraftInput[], steps: DraftStep[]) {
  const problems: Record<string, string> = {};
  if (!name) problems.name = "Give it a name.";
  else if (name.length > LIMITS.name) problems.name = `At most ${LIMITS.name} characters.`;
  else if (!TEMPLATE_NAME.test(name)) problems.name = "Lowercase letters, digits and single hyphens only, like weekly-report.";
  if (description.length > LIMITS.description) problems.description = `At most ${LIMITS.description} characters.`;
  const seen = new Set<string>();
  inputs.forEach((input, i) => {
    if (!INPUT_NAME.test(input.name)) problems[`input-${i}`] = "Lowercase letters, digits and _, starting with a letter.";
    else if (seen.has(input.name)) problems[`input-${i}`] = "Two inputs can't share a name.";
    seen.add(input.name);
  });
  if (steps.length === 0) problems.steps = "Add at least one step.";
  if (steps.length > LIMITS.steps) problems.steps = `At most ${LIMITS.steps} steps.`;
  steps.forEach((step, i) => {
    if (step.kind === "playbook") {
      if (!step.playbook_id) problems[`step-${i}`] = "Pick the playbook to run here.";
      return;
    }
    if (!step.title.trim()) problems[`step-${i}`] = "Give the step a title.";
    else if (!step.prompt.trim()) problems[`step-${i}`] = "Write what the agent should do.";
    else if (step.prompt.length > LIMITS.prompt) problems[`step-${i}`] = `At most ${LIMITS.prompt.toLocaleString()} characters.`;
    else {
      const unknown = placeholdersIn(step.prompt).filter((p) => !seen.has(p));
      if (unknown.length) problems[`step-${i}`] = `${unknown.map((u) => `{{${u}}}`).join(", ")} names no input. Add it above.`;
    }
  });
  return problems;
}

// Everything the form edits, in one value, so "unsaved" is one comparison.
type Draft = { name: string; description: string; inputs: DraftInput[]; steps: DraftStep[] };

// The create and edit form: name, inputs, then steps in order, moved up and down; checks as the user types.
function PlaybookForm({
  playbook,
  all,
  onDirtyChange,
  onDone,
}: {
  playbook?: Playbook;
  all: Playbook[];
  /** Told on every edit whether the form now differs from where it started, so the page can hold other forms. */
  onDirtyChange: (dirty: boolean) => void;
  onDone: () => void;
}) {
  const create = useCreatePlaybook();
  const update = useUpdatePlaybook();
  const save = playbook ? update : create;
  // Where the form started, kept from its first render: what "unsaved changes" are measured against.
  const [initial] = useState<Draft>(() => ({
    name: playbook?.name ?? "",
    description: playbook?.description ?? "",
    inputs: playbook?.inputs.map(toDraftInput) ?? [],
    steps: playbook?.steps.map(toDraftStep) ?? [blankStep()],
  }));
  const [draft, setDraft] = useState(initial);
  const { name, description, inputs, steps } = draft;
  const [tried, setTried] = useState(false);
  const id = playbook?.id ?? "new";
  const problems = problemsOf(name, description, inputs, steps);
  const valid = Object.keys(problems).length === 0;
  const shown = (key: string) => (tried ? problems[key] : undefined);
  // Another playbook can be embedded; this one can't embed itself (the server also refuses longer loops).
  const embeddable = all.filter((p) => p.id !== playbook?.id);
  // Moved and removed steps slide to their new places instead of swapping in place.
  const { measure, track } = useFlip();
  const { asking, keep, discard, cancel, onKeyDown, cancelButton } = useUnsavedChanges({
    dirty: differs(draft, initial),
    saving: save.isPending,
    onClose: onDone,
  });

  // Any edit: keep it, clear a stale save error, and tell the page whether anything is unsaved now.
  function change(next: Partial<Draft>) {
    const merged = { ...draft, ...next };
    setDraft(merged);
    save.reset();
    onDirtyChange(differs(merged, initial));
  }
  function changeInput(index: number, next: Partial<DraftInput>) {
    change({ inputs: inputs.map((input, i) => (i === index ? { ...input, ...next } : input)) });
  }
  function changeStep(index: number, next: DraftStep) {
    change({ steps: steps.map((step, i) => (i === index ? next : step)) });
  }
  function move(index: number, by: -1 | 1) {
    measure();
    const next = [...steps];
    [next[index], next[index + by]] = [next[index + by], next[index]];
    change({ steps: next });
  }
  // The steps below a removed one slide up to close the gap.
  function remove(index: number) {
    measure();
    change({ steps: steps.filter((_, j) => j !== index) });
  }

  function submit() {
    setTried(true);
    if (!valid || save.isPending) return;
    const body = {
      name,
      description: description.trim(),
      inputs: inputs.map((i) => ({
        name: i.name,
        description: i.description.trim(),
        default: i.hasDefault ? i.default : null,
      })),
      steps: steps.map((s) =>
        s.kind === "prompt"
          ? { kind: "prompt" as const, title: s.title.trim(), prompt: s.prompt, tools: s.tools }
          : { kind: "playbook" as const, playbook_id: s.playbook_id },
      ),
    };
    if (playbook) update.mutate({ id: playbook.id, change: { ...body, version: playbook.version } }, { onSuccess: onDone });
    else create.mutate(body, { onSuccess: onDone });
  }

  return (
    <form
      className="flex flex-col gap-5 border bg-card p-4 shadow-[inset_2px_0_0_var(--primary)]"
      onSubmit={(event) => {
        event.preventDefault();
        submit();
      }}
      onKeyDown={onKeyDown}
      aria-label={playbook ? `Edit ${playbook.name}` : "New playbook"}
    >
      <div className="grid gap-4 sm:grid-cols-2">
        <div className="flex flex-col gap-1.5">
          <Label htmlFor={`${id}-name`}>Name</Label>
          <Input
            id={`${id}-name`}
            value={name}
            onChange={(event) => change({ name: event.target.value.toLowerCase().replace(/\s/g, "-") })}
            placeholder="weekly-report"
            autoComplete="off"
            spellCheck={false}
            className="font-mono"
            autoFocus={!playbook}
            aria-invalid={shown("name") ? true : undefined}
          />
          <FieldHint problem={shown("name")} hint="Lowercase letters, digits and hyphens." />
        </div>
        <div className="flex flex-col gap-1.5">
          <Label htmlFor={`${id}-description`}>
            Description <span className="font-normal text-muted-foreground">(optional)</span>
          </Label>
          <Input
            id={`${id}-description`}
            value={description}
            onChange={(event) => change({ description: event.target.value })}
            placeholder="Sum up the week's notes"
            aria-invalid={problems.description ? true : undefined}
          />
          <FieldHint problem={problems.description} hint="Shown in the list and when you pick one to run." />
        </div>
      </div>

      <section className="flex flex-col gap-2">
        <div className="flex items-baseline justify-between border-b pb-1">
          <h2 className="text-[12.5px] font-bold">Inputs</h2>
          <span className="text-xs text-muted-foreground">Asked for when you start it; use them as {"{{name}}"}.</span>
        </div>
        {inputs.length === 0 && <p className="text-xs text-muted-foreground">None. Steps run with the same words every time.</p>}
        {inputs.map((input, i) => (
          <div key={i} className="flex flex-col gap-1">
            <div className="flex items-center gap-2">
              <Input
                aria-label={`Input ${i + 1} name`}
                value={input.name}
                placeholder="topic"
                className="w-40 font-mono"
                spellCheck={false}
                onChange={(event) => changeInput(i, { name: event.target.value.toLowerCase() })}
                aria-invalid={shown(`input-${i}`) ? true : undefined}
              />
              <Input
                aria-label={`Input ${i + 1} description`}
                value={input.description}
                placeholder="What to fill in (optional)"
                onChange={(event) => changeInput(i, { description: event.target.value })}
              />
              <Input
                aria-label={`Input ${i + 1} default`}
                value={input.default}
                placeholder="No default: required"
                className="w-44"
                onChange={(event) =>
                  changeInput(i, { default: event.target.value, hasDefault: event.target.value !== "" })
                }
              />
              <Button
                type="button"
                variant="ghost"
                size="icon"
                aria-label={`Remove input ${input.name || i + 1}`}
                onClick={() => change({ inputs: inputs.filter((_, j) => j !== i) })}
              >
                <X />
              </Button>
            </div>
            {shown(`input-${i}`) && <p className="text-xs text-destructive">{shown(`input-${i}`)}</p>}
          </div>
        ))}
        {inputs.length < LIMITS.inputs && (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="self-start"
            onClick={() =>
              change({ inputs: [...inputs, { name: "", description: "", default: "", hasDefault: false }] })
            }
          >
            <Plus data-icon="inline-start" />
            Add input
          </Button>
        )}
      </section>

      <section className="flex flex-col gap-2">
        <div className="flex items-baseline justify-between border-b pb-1">
          <h2 className="text-[12.5px] font-bold">Steps</h2>
          <span className="text-xs text-muted-foreground tabular-nums">
            {steps.length} / {LIMITS.steps} · each one is sent after the last one finished
          </span>
        </div>
        {shown("steps") && <p className="text-xs text-destructive">{shown("steps")}</p>}
        <ol className="flex flex-col">
          {steps.map((step, i) => (
            <li
              key={step.key}
              ref={track(step.key)}
              className={cn(
                "flex flex-col gap-2 border border-b-0 bg-card p-3 last:border-b",
                // An added step fades in where it lands; the steps the form opened with are simply there.
                !initial.steps.some((s) => s.key === step.key) && "animate-in duration-200 ease-out fade-in slide-in-from-top-1",
              )}
            >
              <div className="flex items-center gap-2">
                <span className="w-5 font-mono text-xs text-muted-foreground tabular-nums">{i + 1}</span>
                <span className="font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
                  {step.kind === "prompt" ? "Prompt" : "Embedded playbook"}
                </span>
                <span className="ml-auto flex gap-0.5">
                  <StepAction
                    label={`Move step ${i + 1} up`}
                    hint={i === 0 ? "This is already the first step" : "Move up"}
                    disabled={i === 0}
                    onClick={() => move(i, -1)}
                  >
                    <ArrowUp />
                  </StepAction>
                  <StepAction
                    label={`Move step ${i + 1} down`}
                    hint={i === steps.length - 1 ? "This is already the last step" : "Move down"}
                    disabled={i === steps.length - 1}
                    onClick={() => move(i, 1)}
                  >
                    <ArrowDown />
                  </StepAction>
                  <StepAction
                    label={`Remove step ${i + 1}`}
                    hint={steps.length === 1 ? "A playbook needs at least one step" : "Remove step"}
                    disabled={steps.length === 1}
                    onClick={() => remove(i)}
                  >
                    <Trash2 />
                  </StepAction>
                </span>
              </div>
              {step.kind === "prompt" ? (
                <PromptStepFields id={`${id}-step-${i}`} step={step} onChange={(next) => changeStep(i, next)} />
              ) : (
                <select
                  aria-label={`Playbook for step ${i + 1}`}
                  value={step.playbook_id}
                  onChange={(event) =>
                    changeStep(i, { kind: "playbook", playbook_id: event.target.value, key: step.key })
                  }
                  className="h-8 border border-input bg-card px-2 font-mono text-sm focus-visible:outline-2 focus-visible:-outline-offset-1 focus-visible:outline-ring"
                >
                  <option value="">Pick a playbook…</option>
                  {embeddable.map((p) => (
                    <option key={p.id} value={p.id}>
                      {p.name} ({p.steps.length} step{p.steps.length === 1 ? "" : "s"})
                    </option>
                  ))}
                </select>
              )}
              {shown(`step-${i}`) && <p className="text-xs text-destructive">{shown(`step-${i}`)}</p>}
            </li>
          ))}
        </ol>
        {steps.length >= LIMITS.steps && (
          <p className="text-xs text-muted-foreground">
            {LIMITS.steps} steps is the most a playbook can have. Split it into two and embed one in the other.
          </p>
        )}
        {steps.length < LIMITS.steps && (
          <div className="flex gap-1">
            <Button
              type="button"
              variant="ghost"
              size="sm"
              onClick={() => change({ steps: [...steps, blankStep()] })}
            >
              <Plus data-icon="inline-start" />
              Add step
            </Button>
            <Tooltip>
              <TooltipTrigger asChild>
                <span tabIndex={embeddable.length === 0 ? 0 : undefined}>
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    disabled={embeddable.length === 0}
                    onClick={() => change({ steps: [...steps, { kind: "playbook", playbook_id: "", key: newStepKey() }] })}
                  >
                    <Workflow data-icon="inline-start" />
                    Embed a playbook
                  </Button>
                </span>
              </TooltipTrigger>
              <TooltipContent side="top">
                {embeddable.length === 0
                  ? "Save another playbook first; then this one can run it as a step"
                  : "Run another playbook's steps here, with the same inputs by name"}
              </TooltipContent>
            </Tooltip>
          </div>
        )}
      </section>

      {save.isError && (
        <p role="alert" className="flex items-start gap-1.5 text-sm text-pretty text-destructive">
          <CircleAlert className="mt-0.5 size-4 shrink-0" />
          <span>
            Couldn&apos;t save {playbook ? "your changes" : "the playbook"}: {save.error.message}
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
            <TooltipTrigger asChild>
              <span tabIndex={save.isPending ? 0 : undefined}>
                <Button type="submit" disabled={save.isPending}>
                  {save.isPending && <Loader2 className="animate-spin" data-icon="inline-start" />}
                  {save.isPending ? "Saving…" : playbook ? "Save changes" : "Save playbook"}
                </Button>
              </span>
            </TooltipTrigger>
            <TooltipContent side="top">
              {save.isPending
                ? "Saving your playbook…"
                : tried && !valid
                  ? "Fix the fields marked in red first"
                  : playbook
                    ? `Save as version ${playbook.version + 1}`
                    : "Save it, then run it from here or from a chat"}
            </TooltipContent>
          </Tooltip>
        </div>
      )}
    </form>
  );
}

// Whether a playbook draft differs from where it started; drafts are plain data, so their JSON compares them.
function differs(a: Draft, b: Draft): boolean {
  // Steps compare by content and order; their keys are the form's own (JSON leaves out an undefined key).
  const content = (draft: Draft) =>
    JSON.stringify({ ...draft, steps: draft.steps.map((step) => ({ ...step, key: undefined })) });
  return content(a) !== content(b);
}

// A prompt step's title, prompt and optional tool limit.
function PromptStepFields({
  id,
  step,
  onChange,
}: {
  id: string;
  step: Extract<DraftStep, { kind: "prompt" }>;
  onChange: (next: DraftStep) => void;
}) {
  const limited = step.tools !== null;
  return (
    <div className="flex flex-col gap-2">
      <Input
        aria-label="Step title"
        value={step.title}
        maxLength={LIMITS.title}
        placeholder="Summarize"
        onChange={(event) => onChange({ ...step, title: event.target.value })}
      />
      <Textarea
        id={`${id}-prompt`}
        aria-label="What the agent should do"
        value={step.prompt}
        rows={3}
        placeholder="Read the notes about {{topic}} in notes/ and list the main points."
        className="max-h-72 font-mono text-xs"
        onChange={(event) => onChange({ ...step, prompt: event.target.value })}
      />
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs">
        <label className="flex items-center gap-1.5 text-muted-foreground">
          <input
            type="checkbox"
            checked={limited}
            onChange={(event) => onChange({ ...step, tools: event.target.checked ? ["read", "ls"] : null })}
          />
          Limit tools
        </label>
        {limited &&
          STEP_TOOLS.map((tool) => (
            <label key={tool} className={cn("flex items-center gap-1 font-mono", !step.tools?.includes(tool) && "text-muted-foreground")}>
              <input
                type="checkbox"
                checked={step.tools?.includes(tool) ?? false}
                onChange={(event) =>
                  onChange({
                    ...step,
                    tools: event.target.checked
                      ? [...(step.tools ?? []), tool]
                      : (step.tools ?? []).filter((t) => t !== tool),
                  })
                }
              />
              {tool}
            </label>
          ))}
        {!limited && <span className="text-muted-foreground">Uses every tool the chat has.</span>}
      </div>
    </div>
  );
}

// A field's problem in red, or its hint when there is none.
function FieldHint({ problem, hint }: { problem?: string; hint: string }) {
  return <p className={problem ? "text-xs text-destructive" : "text-xs text-muted-foreground"}>{problem ?? hint}</p>;
}

// An icon button for a step row, with a tooltip that says why when it's disabled.
function StepAction({
  label,
  hint,
  disabled,
  onClick,
  children,
}: {
  label: string;
  hint: string;
  disabled: boolean;
  onClick: () => void;
  children: ReactNode;
}) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        {/* A disabled button gets no hover or focus, so the span carries the tooltip. */}
        <span tabIndex={disabled ? 0 : undefined} aria-label={disabled ? `${label}: ${hint}` : undefined}>
          <Button type="button" variant="ghost" size="icon" disabled={disabled} aria-label={label} onClick={onClick}>
            {children}
          </Button>
        </span>
      </TooltipTrigger>
      <TooltipContent side="top">{hint}</TooltipContent>
    </Tooltip>
  );
}
