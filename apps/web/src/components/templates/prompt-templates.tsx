"use client";

import { CircleAlert, FileText, Loader2, Pencil, Plus, Trash2 } from "lucide-react";
import { useState } from "react";

import { LoadError } from "@/components/load-error";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import { Textarea } from "@/components/ui/textarea";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { DiscardChanges, FINISH_OPEN_EDIT, useUnsavedChanges, Waits } from "@/components/unsaved-changes";
import type { PromptTemplate } from "@/lib/api/client";
import {
  useCreatePromptTemplate,
  useDeletePromptTemplate,
  usePromptTemplates,
  useUpdatePromptTemplate,
} from "@/lib/api/queries";
import { MAX_TEMPLATE_NAME, TEMPLATE_NAME } from "@/lib/commands";

// The server's limits (ADR-044 §2), checked here too so the form says what's wrong before saving.
const MAX_BODY = 10_000;
const MAX_DESCRIPTION = 200;

// The prompt templates page: the user's saved prompts, typed in the composer as `/name args` (ADR-044).
export function PromptTemplates() {
  const templates = usePromptTemplates();
  // Which form is open: a new template, one being edited (by id), or none.
  const [editing, setEditing] = useState<"new" | string | null>(null);
  // Whether that form has changes it hasn't saved; opening another one waits until it's saved or cancelled.
  const [dirty, setDirty] = useState(false);
  // A form still on the page: an edited template deleted in another tab takes its form (and its block) with it.
  const formOpen = editing === "new" || (templates.data ?? []).some((t) => t.id === editing);
  const waits = formOpen && dirty ? FINISH_OPEN_EDIT : null;

  // Opens a form (or closes it, with null); the new one starts with nothing unsaved.
  function open(next: "new" | string | null) {
    setEditing(next);
    setDirty(false);
  }

  return (
    <div className="mx-auto flex w-full max-w-2xl flex-col gap-6 p-6">
      <header className="flex items-start justify-between gap-4">
        <div className="flex flex-col gap-1">
          <h1 className="text-xl font-semibold tracking-tight text-balance">Prompt templates</h1>
          <p className="text-sm text-pretty text-muted-foreground">
            Save prompts you send often, then type <span className="font-mono text-foreground">/name</span> in any
            chat to use one. Skills show up in the same menu as{" "}
            <span className="font-mono text-foreground">/skill:name</span>.
          </p>
        </div>
        {/* With no templates the empty state has its own button; one yellow button per view (DESIGN.md). */}
        {editing !== "new" && templates.isSuccess && templates.data.length > 0 && (
          <Waits reason={waits}>
            <Button onClick={() => open("new")} disabled={waits !== null}>
              <Plus data-icon="inline-start" />
              New template
            </Button>
          </Waits>
        )}
      </header>

      {editing === "new" && <TemplateForm onDirtyChange={setDirty} onDone={() => open(null)} />}

      {templates.isPending && (
        <div className="flex flex-col gap-3" aria-label="Loading templates">
          <Skeleton className="h-20 w-full" />
          <Skeleton className="h-20 w-full" />
        </div>
      )}
      {templates.isError && (
        <LoadError
          what="your templates"
          error={templates.error}
          onRetry={() => void templates.refetch()}
          retrying={templates.isFetching}
        />
      )}
      {templates.isSuccess && templates.data.length === 0 && editing !== "new" && (
        <div className="flex flex-col items-center gap-3 border border-dashed px-6 py-10 text-center">
          <FileText className="size-6 text-muted-foreground" strokeWidth={1.5} />
          <div className="flex flex-col gap-1">
            <p className="text-sm font-semibold">No templates yet</p>
            <p className="max-w-sm text-sm text-pretty text-muted-foreground">
              A template like <span className="font-mono text-foreground">/review $1</span> turns{" "}
              <span className="font-mono text-foreground">/review app.py</span> into your full review prompt.
            </p>
          </div>
          <Button onClick={() => open("new")}>
            <Plus data-icon="inline-start" />
            Make your first template
          </Button>
        </div>
      )}
      {templates.isSuccess && templates.data.length > 0 && (
        <ul className="flex flex-col gap-3">
          {templates.data.map((template) =>
            editing === template.id ? (
              <li key={template.id}>
                <TemplateForm template={template} onDirtyChange={setDirty} onDone={() => open(null)} />
              </li>
            ) : (
              <TemplateCard key={template.id} template={template} waits={waits} onEdit={() => open(template.id)} />
            ),
          )}
        </ul>
      )}
    </div>
  );
}

// One saved template: its command, usage, description and body, with edit and delete.
function TemplateCard({
  template,
  waits,
  onEdit,
}: {
  template: PromptTemplate;
  /** Why Edit can't open now (another form has unsaved changes), or null. */
  waits: string | null;
  onEdit: () => void;
}) {
  const remove = useDeletePromptTemplate();
  const [confirming, setConfirming] = useState(false);

  return (
    <li className="flex flex-col gap-3 border bg-card p-4">
      <div className="flex items-start justify-between gap-3">
        <div className="flex min-w-0 flex-col gap-0.5">
          <span className="flex flex-wrap items-baseline gap-2">
            <span className="font-mono text-sm font-semibold text-link">/{template.name}</span>
            {template.argument_hint && (
              <span className="font-mono text-xs text-muted-foreground">{template.argument_hint}</span>
            )}
          </span>
          {template.description && (
            <span className="text-sm text-pretty text-muted-foreground">{template.description}</span>
          )}
        </div>
        <div className="flex shrink-0 gap-1">
          <Waits reason={waits}>
            <Button
              variant="ghost"
              size="sm"
              onClick={onEdit}
              disabled={waits !== null}
              aria-label={`Edit /${template.name}`}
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
              onClick={() => setConfirming(true)}
              aria-label={`Delete /${template.name}`}
            >
              <Trash2 data-icon="inline-start" />
              Delete
            </Button>
          )}
        </div>
      </div>
      <pre className="max-h-40 overflow-y-auto border bg-muted px-3 py-2 font-mono text-xs whitespace-pre-wrap">
        {template.body}
      </pre>
      {confirming && (
        <div className="flex items-center justify-end gap-2 border-t pt-3">
          <span className="mr-auto text-xs text-pretty text-muted-foreground">
            Delete /{template.name}? Typing it will stop working at once.
          </span>
          <Button variant="ghost" size="sm" onClick={() => setConfirming(false)} disabled={remove.isPending}>
            Cancel
          </Button>
          <Button
            variant="destructive"
            size="sm"
            disabled={remove.isPending}
            onClick={() => remove.mutate(template.id)}
          >
            {remove.isPending && <Loader2 className="animate-spin" data-icon="inline-start" />}
            Delete template
          </Button>
        </div>
      )}
      {remove.isError && (
        <p role="alert" className="text-sm text-destructive">
          Couldn&apos;t delete /{template.name}: {remove.error.message}
        </p>
      )}
    </li>
  );
}

// What's wrong with a name as typed, or null when the API will take it.
function nameProblem(name: string): string | null {
  if (!name) return "Give it a name: it's what you type after the /.";
  if (name.length > MAX_TEMPLATE_NAME) return `At most ${MAX_TEMPLATE_NAME} characters.`;
  if (!TEMPLATE_NAME.test(name)) return "Lowercase letters, digits and single hyphens only, like fix-tests.";
  return null;
}

// A template's editable fields.
type TemplateFields = { name: string; description: string; body: string };

// The create and edit form, with checks as the user types and a cheat sheet for placeholders.
function TemplateForm({
  template,
  onDirtyChange,
  onDone,
}: {
  template?: PromptTemplate;
  /** Told on every edit whether the form now differs from where it started, so the page can hold other forms. */
  onDirtyChange: (dirty: boolean) => void;
  onDone: () => void;
}) {
  const create = useCreatePromptTemplate();
  const update = useUpdatePromptTemplate();
  const save = template ? update : create;
  // Where the form started, kept from its first render: what "unsaved changes" are measured against.
  const [initial] = useState<TemplateFields>(() => ({
    name: template?.name ?? "",
    description: template?.description ?? "",
    body: template?.body ?? "",
  }));
  const [fields, setFields] = useState(initial);
  const { name, description, body } = fields;
  // Problems show once a field was left or a save was tried, not on the first keystroke.
  const [touched, setTouched] = useState({ name: false, body: false });
  const id = template?.id ?? "new";
  const dirty = differs(fields, initial);
  const { asking, keep, discard, cancel, onKeyDown, cancelButton } = useUnsavedChanges({
    dirty,
    saving: save.isPending,
    onClose: onDone,
  });

  // One field changed: keep it, clear a stale save error, and tell the page whether anything is unsaved now.
  function edit(change: Partial<TemplateFields>) {
    const next = { ...fields, ...change };
    setFields(next);
    save.reset();
    onDirtyChange(differs(next, initial));
  }

  const problems = {
    name: nameProblem(name),
    body: !body.trim() ? "Write the prompt this command sends." : body.length > MAX_BODY ? `At most ${MAX_BODY.toLocaleString()} characters.` : null,
    description: description.length > MAX_DESCRIPTION ? `At most ${MAX_DESCRIPTION} characters.` : null,
  };
  const valid = !problems.name && !problems.body && !problems.description;
  const showName = touched.name && problems.name;
  const showBody = touched.body && problems.body;

  function submit() {
    setTouched({ name: true, body: true });
    if (!valid || save.isPending) return;
    const fields = { name, description: description.trim(), body };
    const options = { onSuccess: onDone };
    if (template) update.mutate({ id: template.id, change: fields }, options);
    else create.mutate(fields, options);
  }

  return (
    <form
      className="flex flex-col gap-4 border bg-card p-4 shadow-[inset_2px_0_0_var(--primary)]"
      onSubmit={(event) => {
        event.preventDefault();
        submit();
      }}
      onKeyDown={onKeyDown}
      aria-label={template ? `Edit /${template.name}` : "New template"}
    >
      <div className="flex flex-col gap-1.5">
        <Label htmlFor={`${id}-name`}>Command</Label>
        <div className="flex items-center">
          <span className="flex h-8 items-center border border-r-0 border-input bg-muted px-2 font-mono text-sm text-muted-foreground">
            /
          </span>
          <Input
            id={`${id}-name`}
            value={name}
            onChange={(event) => edit({ name: event.target.value.toLowerCase().replace(/\s/g, "-") })}
            onBlur={() => setTouched((t) => ({ ...t, name: true }))}
            placeholder="review"
            autoComplete="off"
            spellCheck={false}
            maxLength={MAX_TEMPLATE_NAME + 8}
            className="font-mono"
            autoFocus={!template}
            aria-invalid={showName ? true : undefined}
            aria-describedby={`${id}-name-hint`}
          />
        </div>
        <p id={`${id}-name-hint`} className={showName ? "text-xs text-destructive" : "text-xs text-muted-foreground"}>
          {showName || "What you type after the /. Lowercase letters, digits and hyphens."}
        </p>
      </div>

      <div className="flex flex-col gap-1.5">
        <Label htmlFor={`${id}-description`}>
          Description <span className="font-normal text-muted-foreground">(optional)</span>
        </Label>
        <Input
          id={`${id}-description`}
          value={description}
          onChange={(event) => edit({ description: event.target.value })}
          placeholder="Review a file for bugs"
          aria-invalid={problems.description ? true : undefined}
          aria-describedby={`${id}-description-hint`}
        />
        <p
          id={`${id}-description-hint`}
          className={problems.description ? "text-xs text-destructive" : "text-xs text-muted-foreground"}
        >
          {problems.description ?? "Shown in the / menu. Left empty, the menu shows the prompt's first line."}
        </p>
      </div>

      <div className="flex flex-col gap-1.5">
        <div className="flex items-baseline justify-between">
          <Label htmlFor={`${id}-body`}>Prompt</Label>
          <span
            className={
              body.length > MAX_BODY ? "text-xs tabular-nums text-destructive" : "text-xs tabular-nums text-muted-foreground"
            }
          >
            {body.length.toLocaleString()} / {MAX_BODY.toLocaleString()}
          </span>
        </div>
        <Textarea
          id={`${id}-body`}
          value={body}
          onChange={(event) => edit({ body: event.target.value })}
          onBlur={() => setTouched((t) => ({ ...t, body: true }))}
          placeholder={"Review $1 for bugs, unclear names and missing tests.\nFocus on ${2:-anything that looks off}."}
          rows={6}
          className="max-h-96 font-mono text-xs"
          aria-invalid={showBody ? true : undefined}
          aria-describedby={`${id}-body-hint ${id}-syntax`}
        />
        {showBody && (
          <p id={`${id}-body-hint`} className="text-xs text-destructive">
            {showBody}
          </p>
        )}
        <dl
          id={`${id}-syntax`}
          className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 border bg-muted px-3 py-2 text-xs text-muted-foreground"
        >
          <dt className="font-mono text-foreground">$1 $2 …</dt>
          <dd>The first, second… word you type after the command. Use &quot;quotes&quot; for several words.</dd>
          <dt className="font-mono text-foreground">$ARGUMENTS</dt>
          <dd>Everything you type after the command.</dd>
          <dt className="font-mono text-foreground">{"${2:-text}"}</dt>
          <dd>Word 2, or “text” if you leave it out. Without a default, a missing word stops the send.</dd>
          <dt className="font-mono text-foreground">\$</dt>
          <dd>A plain dollar sign. No placeholders? What you type is added after the prompt.</dd>
        </dl>
      </div>

      {save.isError && (
        <p role="alert" className="flex items-start gap-1.5 text-sm text-destructive">
          <CircleAlert className="mt-0.5 size-4 shrink-0" />
          {save.error.message}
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
              <span tabIndex={save.isPending ? 0 : undefined}>
                <Button type="submit" disabled={save.isPending}>
                  {save.isPending && <Loader2 className="animate-spin" data-icon="inline-start" />}
                  {save.isPending ? "Saving…" : template ? "Save changes" : "Save template"}
                </Button>
              </span>
            </TooltipTrigger>
            <TooltipContent side="top">
              {save.isPending
                ? "Saving your template…"
                : valid
                  ? "Save it and use it as /" + name
                  : "Fix the fields marked in red first"}
            </TooltipContent>
          </Tooltip>
        </div>
      )}
    </form>
  );
}

// Whether a template form's fields differ from where they started.
function differs(a: TemplateFields, b: TemplateFields): boolean {
  return a.name !== b.name || a.description !== b.description || a.body !== b.body;
}
