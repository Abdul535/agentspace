"use client";

import { CircleAlert, ListChecks, Loader2, Play } from "lucide-react";
import Link from "next/link";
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
import type { Playbook } from "@/lib/api/client";
import { usePlaybooks } from "@/lib/api/queries";
import { LIMITS } from "@/lib/playbooks";
import { cn } from "@/lib/utils";

// Picks a playbook (unless one is given) and asks for its inputs, then hands them to `onRun`, which starts it.
// `onRun` may be async and throw: its message shows in the dialog, which stays open so nothing typed is lost.
export function RunPlaybookDialog({
  open,
  onOpenChange,
  playbook: fixed,
  inNewChat = false,
  onRun,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  playbook?: Playbook;
  /** Whether the run opens a new chat (the playbooks page) rather than running in the open one. */
  inNewChat?: boolean;
  onRun: (playbook: Playbook, inputs: Record<string, string>) => void | Promise<void>;
}) {
  const playbooks = usePlaybooks(open && !fixed);
  const [pickedId, setPickedId] = useState<string | null>(null);
  const picked = fixed ?? playbooks.data?.find((p) => p.id === pickedId) ?? null;
  const where = inNewChat ? "in a new chat" : "in this chat";

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        onOpenChange(next);
        if (!next) setPickedId(null);
      }}
    >
      <DialogContent className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>{picked ? `Run ${picked.name}` : "Run a playbook"}</DialogTitle>
          <DialogDescription>
            {picked
              ? `${picked.steps.length} step${picked.steps.length === 1 ? "" : "s"}, sent one at a time ${where}. Stop it any time; Resume picks it up again.`
              : `Pick one of your saved playbooks. Its steps run one after another ${where}.`}
          </DialogDescription>
        </DialogHeader>
        {picked ? (
          // Keyed by playbook, so switching starts with that playbook's defaults.
          <InputsForm
            key={picked.id}
            playbook={picked}
            inNewChat={inNewChat}
            onBack={fixed ? undefined : () => setPickedId(null)}
            onRun={(inputs) => onRun(picked, inputs)}
          />
        ) : (
          <Picker playbooks={playbooks} onPick={setPickedId} />
        )}
      </DialogContent>
    </Dialog>
  );
}

// The list to pick from, with its loading, error and empty states.
function Picker({ playbooks, onPick }: { playbooks: ReturnType<typeof usePlaybooks>; onPick: (id: string) => void }) {
  if (playbooks.isPending) {
    return (
      <div className="flex flex-col gap-2" aria-label="Loading playbooks">
        <Skeleton className="h-12 w-full" />
        <Skeleton className="h-12 w-full" />
      </div>
    );
  }
  if (playbooks.isError) {
    return (
      <LoadError
        what="your playbooks"
        error={playbooks.error}
        onRetry={() => void playbooks.refetch()}
        retrying={playbooks.isFetching}
      />
    );
  }
  if (playbooks.data.length === 0) {
    return (
      <div className="flex flex-col items-center gap-3 border border-dashed px-6 py-8 text-center">
        <ListChecks className="size-6 text-muted-foreground" strokeWidth={1.5} />
        <p className="max-w-xs text-sm text-pretty text-muted-foreground">
          No playbooks yet. Save the steps you repeat, and run them here in one go.
        </p>
        <Button asChild>
          <Link href="/playbooks">Make a playbook</Link>
        </Button>
      </div>
    );
  }
  return (
    <ul className="flex max-h-80 flex-col overflow-y-auto border">
      {playbooks.data.map((p) => (
        <li key={p.id} className="border-b last:border-b-0">
          <button
            type="button"
            onClick={() => onPick(p.id)}
            className="flex w-full flex-col gap-0.5 px-3 py-2 text-left transition-colors duration-150 hover:bg-accent focus-visible:bg-accent focus-visible:outline-none"
          >
            <span className="flex items-baseline justify-between gap-3">
              <span className="font-mono text-sm font-semibold text-link">{p.name}</span>
              <span className="font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase tabular-nums">
                {p.steps.length} step{p.steps.length === 1 ? "" : "s"}
              </span>
            </span>
            {p.description && <span className="text-xs text-pretty text-muted-foreground">{p.description}</span>}
          </button>
        </li>
      ))}
    </ul>
  );
}

// One field per input, prefilled with its default; a required one must be filled before Run.
function InputsForm({
  playbook,
  inNewChat,
  onBack,
  onRun,
}: {
  playbook: Playbook;
  inNewChat: boolean;
  onBack?: () => void;
  onRun: (inputs: Record<string, string>) => void | Promise<void>;
}) {
  const [values, setValues] = useState<Record<string, string>>(() =>
    Object.fromEntries(playbook.inputs.map((i) => [i.name, i.default ?? ""])),
  );
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // Unique per form, so two dialogs (or a closing one) never share field ids.
  const uid = useId();
  const missing = playbook.inputs.filter((i) => i.default == null && !values[i.name]?.trim()).map((i) => i.name);
  const blocked = pending ? "Starting the playbook…" : missing.length ? `Fill in ${missing.join(", ")} first.` : null;

  async function submit() {
    if (blocked) return;
    setPending(true);
    setError(null);
    try {
      // An emptied field with a default falls back to the default, as the server would.
      const inputs = Object.fromEntries(
        playbook.inputs.filter((i) => values[i.name]?.trim()).map((i) => [i.name, values[i.name]]),
      );
      await onRun(inputs);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setPending(false);
    }
  }

  return (
    <form
      className="flex flex-col gap-4"
      onSubmit={(event) => {
        event.preventDefault();
        void submit();
      }}
    >
      {playbook.inputs.length === 0 ? (
        <p className="text-sm text-muted-foreground">This playbook takes no inputs.</p>
      ) : (
        playbook.inputs.map((input, i) => (
          <div key={input.name} className="flex flex-col gap-1.5">
            <Label htmlFor={`${uid}-${input.name}`} className="font-mono">
              {input.name}
              {input.default == null && <span className="text-muted-foreground"> · required</span>}
            </Label>
            <Input
              id={`${uid}-${input.name}`}
              value={values[input.name] ?? ""}
              autoFocus={i === 0}
              maxLength={LIMITS.value}
              placeholder={input.default ?? ""}
              onChange={(event) => setValues((v) => ({ ...v, [input.name]: event.target.value }))}
              aria-describedby={input.description ? `${uid}-${input.name}-hint` : undefined}
            />
            {input.description && (
              <p id={`${uid}-${input.name}-hint`} className="text-xs text-muted-foreground">
                {input.description}
              </p>
            )}
          </div>
        ))
      )}
      {error && (
        <p role="alert" className="flex items-start gap-1.5 text-sm text-pretty text-destructive">
          <CircleAlert className="mt-0.5 size-4 shrink-0" />
          <span>
            Couldn&apos;t start {playbook.name}: {error}
          </span>
        </p>
      )}
      <DialogFooter className={cn(onBack && "sm:justify-between")}>
        {onBack && (
          <Button type="button" variant="ghost" onClick={onBack} disabled={pending}>
            Pick another
          </Button>
        )}
        <Tooltip>
          {/* A span keeps the tooltip working: a disabled button gets no hover events. */}
          <TooltipTrigger asChild>
            <span tabIndex={blocked ? 0 : undefined}>
              <Button type="submit" disabled={blocked !== null}>
                {pending ? <Loader2 className="animate-spin" data-icon="inline-start" /> : <Play data-icon="inline-start" />}
                {pending ? "Starting…" : "Run playbook"}
              </Button>
            </span>
          </TooltipTrigger>
          <TooltipContent side="top">
            {blocked ??
              (inNewChat
                ? "Open a new chat and send step 1; the rest follow as each one finishes"
                : "Send step 1 now; the rest follow as each one finishes")}
          </TooltipContent>
        </Tooltip>
      </DialogFooter>
    </form>
  );
}
