"use client";

import { CircleAlert, Loader2, Lock } from "lucide-react";
import { useRouter } from "next/navigation";
import { useId, useState } from "react";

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
import { Textarea } from "@/components/ui/textarea";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { DialogCloseButton, DiscardChanges, useUnsavedChanges } from "@/components/unsaved-changes";
import { useCreateSkill, useUpdateSkill } from "@/lib/api/queries";

import { skillHref } from "./skill-detail";

// The server's limits (ADR-069 §1), checked here too so the form says what's wrong before saving.
const MAX_NAME = 64;
const MAX_DESCRIPTION = 1024;
const MAX_BODY = 50_000;
// Lowercase letters and digits joined by single hyphens: the Agent Skills naming rule (ADR-016).
const SKILL_NAME = /^[a-z0-9]+(-[a-z0-9]+)*$/;

// What the edit form starts from: the skill as it is now.
export type SkillDraft = { name: string; description: string; body: string };

// What's wrong with a name as typed, or null when the API will take it.
function nameProblem(name: string): string | null {
  if (!name) return "Give it a name, like meeting-notes.";
  if (name.length > MAX_NAME) return `At most ${MAX_NAME} characters.`;
  if (!SKILL_NAME.test(name)) return "Lowercase letters, digits and single hyphens only, like meeting-notes.";
  return null;
}

// A typed name as a skill name: lowercase, spaces become hyphens, so "Meeting Notes" just works.
function asName(typed: string) {
  return typed.toLowerCase().replace(/\s+/g, "-");
}

// The New skill / Edit dialog: name, when to use it, and the instructions, checked as the user types.
export function SkillFormDialog({
  open,
  onOpenChange,
  skill,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  skill?: SkillDraft;
}) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      {/* Remounted on each open, so a cancelled draft never comes back half-typed. */}
      {open && <SkillForm skill={skill} onDone={() => onOpenChange(false)} />}
    </Dialog>
  );
}

// The dialog's content; kept apart so its state starts fresh each time the dialog opens.
function SkillForm({ skill, onDone }: { skill?: SkillDraft; onDone: () => void }) {
  const router = useRouter();
  // Unique per form: Next keeps a page it left mounted (hidden), so a fixed id could exist twice.
  const id = useId();
  const create = useCreateSkill();
  const update = useUpdateSkill();
  const save = skill ? update : create;
  const [name, setName] = useState(skill?.name ?? "");
  const [description, setDescription] = useState(skill?.description ?? "");
  const [body, setBody] = useState(skill?.body ?? "");
  // Problems show once a field was left or a save was tried, not on the first keystroke.
  const [touched, setTouched] = useState({ name: false, description: false, body: false });

  const problems = {
    name: skill ? null : nameProblem(name),
    description: !description.trim()
      ? "Say when the agent should use it: it's all the agent sees until it opens the skill."
      : description.length > MAX_DESCRIPTION
        ? `At most ${MAX_DESCRIPTION.toLocaleString()} characters.`
        : null,
    body: !body.trim()
      ? "Write the instructions the agent follows."
      : body.length > MAX_BODY
        ? `At most ${MAX_BODY.toLocaleString()} characters.`
        : null,
  };
  const valid = !problems.name && !problems.description && !problems.body;
  const dirty = skill
    ? description !== skill.description || body !== skill.body
    : Boolean(name || description || body);
  const show = (field: keyof typeof problems) => (touched[field] ? problems[field] : null);
  const { asking, keep, discard, cancel, cancelButton, dialog } = useUnsavedChanges({
    dirty,
    saving: save.isPending,
    onClose: onDone,
  });

  function submit() {
    setTouched({ name: true, description: true, body: true });
    if (!valid || save.isPending) return;
    if (skill) {
      update.mutate({ name: skill.name, change: { description, body } }, { onSuccess: onDone });
    } else {
      // Straight to the new skill's page: the user sees what the agent will see.
      create.mutate(
        { name, description, body },
        {
          onSuccess: (saved) => {
            onDone();
            router.push(skillHref(saved.name));
          },
        },
      );
    }
  }

  return (
    <DialogContent
      className="max-h-[calc(100dvh-2rem)] grid-rows-[auto_minmax(0,1fr)_auto] sm:max-w-2xl"
      // Its own X (below) instead of the built-in one, which would close without asking.
      showCloseButton={false}
      // With changes, Escape and a click outside ask first instead of throwing away what was typed.
      {...dialog}
    >
      <DialogHeader>
        <DialogTitle>{skill ? `Edit ${skill.name}` : "New skill"}</DialogTitle>
        <DialogDescription>
          A how-to guide the agent picks up when a task matches. It shows in your chats from the next message, and
          you can give it to your agents.
        </DialogDescription>
      </DialogHeader>

      <form
        id={`${id}-form`}
        className="-mx-4 flex flex-col gap-5 overflow-y-auto px-4 py-1"
        onSubmit={(event) => {
          event.preventDefault();
          submit();
        }}
        aria-label={skill ? `Edit ${skill.name}` : "New skill"}
      >
        <div className="flex flex-col gap-1.5">
          <Label htmlFor={`${id}-name`}>Name</Label>
          {skill ? (
            <Tooltip>
              {/* A span keeps the tooltip working: a disabled input gets no hover events. */}
              <TooltipTrigger asChild>
                <span tabIndex={0} className="relative block">
                  <Input id={`${id}-name`} value={skill.name} disabled className="pr-8 font-mono" />
                  <Lock className="absolute top-1/2 right-2.5 size-3.5 -translate-y-1/2 text-muted-foreground" />
                </span>
              </TooltipTrigger>
              <TooltipContent side="top" className="max-w-xs text-pretty">
                A skill&apos;s name can&apos;t change: agents, @ mentions and /skill: commands find it by name. To
                rename it, make a new skill and delete this one.
              </TooltipContent>
            </Tooltip>
          ) : (
            <Input
              id={`${id}-name`}
              value={name}
              onChange={(event) => {
                setName(asName(event.target.value));
                save.reset();
              }}
              onBlur={() => setTouched((t) => ({ ...t, name: true }))}
              placeholder="meeting-notes"
              autoComplete="off"
              spellCheck={false}
              maxLength={MAX_NAME + 8}
              className="font-mono"
              autoFocus
              aria-invalid={show("name") ? true : undefined}
              aria-describedby={`${id}-name-hint`}
            />
          )}
          <p id={`${id}-name-hint`} className={show("name") ? "text-xs text-destructive" : "text-xs text-muted-foreground"}>
            {show("name") ||
              (skill ? (
                "Fixed once a skill is made."
              ) : (
                <>
                  Use it as <span className="font-mono text-foreground">@{name || "name"}</span> or{" "}
                  <span className="font-mono text-foreground">/skill:{name || "name"}</span> in a chat. It can&apos;t be
                  changed later.
                </>
              ))}
          </p>
        </div>

        <div className="flex flex-col gap-1.5">
          <div className="flex items-baseline justify-between gap-4">
            <Label htmlFor={`${id}-description`}>When should the agent use this?</Label>
            <Counter length={description.length} max={MAX_DESCRIPTION} />
          </div>
          <Textarea
            id={`${id}-description`}
            value={description}
            onChange={(event) => {
              setDescription(event.target.value);
              save.reset();
            }}
            onBlur={() => setTouched((t) => ({ ...t, description: true }))}
            placeholder="Our team's format for meeting notes. Use whenever the user asks to write up or save notes from a meeting."
            rows={3}
            autoFocus={Boolean(skill)}
            aria-invalid={show("description") ? true : undefined}
            aria-describedby={`${id}-description-hint`}
          />
          <p
            id={`${id}-description-hint`}
            className={show("description") ? "text-xs text-destructive" : "text-xs text-pretty text-muted-foreground"}
          >
            {show("description") ||
              "The agent sees only this line until it opens the skill, so say what it's for and when to use it."}
          </p>
        </div>

        <div className="flex flex-col gap-1.5">
          <div className="flex items-baseline justify-between gap-4">
            <Label htmlFor={`${id}-body`}>Instructions</Label>
            <Counter length={body.length} max={MAX_BODY} />
          </div>
          <Textarea
            id={`${id}-body`}
            value={body}
            onChange={(event) => {
              setBody(event.target.value);
              save.reset();
            }}
            onBlur={() => setTouched((t) => ({ ...t, body: true }))}
            placeholder={
              "# Meeting notes\n\n1. Save them as notes/<date>-<topic>.md.\n2. Start with a ## Decisions section.\n3. End with ## Owners: one line per person and what they own."
            }
            rows={12}
            className="min-h-48 font-mono text-xs"
            aria-invalid={show("body") ? true : undefined}
            aria-describedby={`${id}-body-hint`}
          />
          <p id={`${id}-body-hint`} className={show("body") ? "text-xs text-destructive" : "text-xs text-muted-foreground"}>
            {show("body") || "Markdown. Steps, rules and examples the agent should follow."}
          </p>
        </div>

        {save.isError && (
          <p role="alert" className="flex items-start gap-1.5 text-sm text-pretty text-destructive">
            <CircleAlert className="mt-0.5 size-4 shrink-0" />
            <span>
              Couldn&apos;t save {skill ? "your changes" : "the skill"}: {save.error.message}
            </span>
          </p>
        )}
      </form>

      <DialogFooter>
        {asking ? (
          <DiscardChanges onKeep={keep} onDiscard={discard} className="w-full" />
        ) : (
          <>
            <Button ref={cancelButton} type="button" variant="ghost" onClick={cancel} disabled={save.isPending}>
              Cancel
            </Button>
            <Tooltip>
              {/* A span keeps the tooltip working: a disabled button gets no hover events. */}
              <TooltipTrigger asChild>
                <span tabIndex={save.isPending || (skill && !dirty) ? 0 : undefined}>
                  <Button type="submit" form={`${id}-form`} disabled={save.isPending || (skill && !dirty)}>
                    {save.isPending && <Loader2 className="animate-spin" data-icon="inline-start" />}
                    {save.isPending ? "Saving…" : skill ? "Save changes" : "Create skill"}
                  </Button>
                </span>
              </TooltipTrigger>
              <TooltipContent side="top">
                {save.isPending
                  ? "Saving your skill…"
                  : skill && !dirty
                    ? "Nothing changed yet"
                    : valid
                      ? "Agents see it from your next message"
                      : "Fix the fields marked in red first"}
              </TooltipContent>
            </Tooltip>
          </>
        )}
      </DialogFooter>

      <DialogCloseButton waits={save.isPending ? "Saving your skill…" : null} onClick={cancel} />
    </DialogContent>
  );
}

// "123 / 1,024", red once over the limit.
function Counter({ length, max }: { length: number; max: number }) {
  return (
    <span className={length > max ? "text-xs tabular-nums text-destructive" : "text-xs tabular-nums text-muted-foreground"}>
      {length.toLocaleString()} / {max.toLocaleString()}
    </span>
  );
}
