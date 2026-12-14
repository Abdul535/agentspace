"use client";

import { Loader2, TriangleAlert } from "lucide-react";
import { useState } from "react";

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
import type { ScheduleCreate, Session } from "@/lib/api/client";
import { browserTimeZone, describeFrequency, type Preset, toFrequency } from "@/lib/schedules";
import { cn } from "@/lib/utils";

type Kind = Preset["kind"];

const KINDS: { kind: Kind; label: string }[] = [
  { kind: "daily", label: "Every day" },
  { kind: "weekdays", label: "Weekdays" },
  { kind: "interval", label: "Every few minutes or hours" },
  { kind: "cron", label: "Custom (cron)" },
];

// A native select styled like our inputs: keyboard and screen readers work with no extra code.
const selectClass =
  "h-8 w-full border border-input bg-card px-2 text-sm outline-none focus-visible:outline-2 focus-visible:-outline-offset-1 focus-visible:outline-ring disabled:opacity-50";

// The dialog that schedules a prompt on one of the user's sessions; the API's 422 says why a time is refused.
export function ScheduleForm({
  open,
  onOpenChange,
  sessions,
  defaultSessionId,
  pending,
  error,
  onCreate,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  sessions: Session[];
  defaultSessionId?: string;
  pending: boolean;
  error?: string;
  onCreate: (body: ScheduleCreate) => void;
}) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-lg">
        {/* Remounted on each open, so a new schedule starts from a clean form. */}
        {open && (
          <Fields
            sessions={sessions}
            defaultSessionId={defaultSessionId}
            pending={pending}
            error={error}
            onCreate={onCreate}
            onCancel={() => onOpenChange(false)}
          />
        )}
      </DialogContent>
    </Dialog>
  );
}

function Fields({
  sessions,
  defaultSessionId,
  pending,
  error,
  onCreate,
  onCancel,
}: {
  sessions: Session[];
  defaultSessionId?: string;
  pending: boolean;
  error?: string;
  onCreate: (body: ScheduleCreate) => void;
  onCancel: () => void;
}) {
  const [sessionId, setSessionId] = useState(defaultSessionId ?? sessions[0]?.id ?? "");
  const [name, setName] = useState("");
  const [prompt, setPrompt] = useState("");
  const [kind, setKind] = useState<Kind>("daily");
  const [time, setTime] = useState("09:00");
  const [every, setEvery] = useState("1");
  const [unit, setUnit] = useState<"minutes" | "hours">("hours");
  const [expression, setExpression] = useState("0 9 * * 1");
  const timezone = browserTimeZone();

  const preset: Preset =
    kind === "interval"
      ? { kind, every: Number(every), unit }
      : kind === "cron"
        ? { kind, expression }
        : { kind, time };
  // Checked here so the button can say why it is off; the API checks the timing itself (e.g. every 5 minutes at most).
  const missing = !sessionId
    ? "Pick a session to run it on."
    : !name.trim()
      ? "Give it a name."
      : !prompt.trim()
        ? "Write the prompt it sends."
        : kind === "interval" && !(Number.isInteger(Number(every)) && Number(every) > 0)
          ? "Enter a whole number of minutes or hours."
          : (kind === "daily" || kind === "weekdays") && !/^\d{2}:\d{2}$/.test(time)
            ? "Pick a time."
            : kind === "cron" && !expression.trim()
              ? "Enter a cron expression."
              : undefined;

  function submit(event: React.FormEvent) {
    event.preventDefault();
    if (missing || pending) return;
    onCreate({ session_id: sessionId, name: name.trim(), prompt: prompt.trim(), frequency: toFrequency(preset), timezone });
  }

  return (
    <form onSubmit={submit} className="flex flex-col gap-4">
      <DialogHeader>
        <DialogTitle>New schedule</DialogTitle>
        <DialogDescription className="text-pretty">
          Sends the prompt to the session on a timer, as if you typed it. Each run uses your API key and counts toward
          your sessions running at once.
        </DialogDescription>
      </DialogHeader>

      <div className="flex flex-col gap-1.5">
        <Label htmlFor="schedule-session">Session</Label>
        <select id="schedule-session" className={selectClass} value={sessionId} onChange={(e) => setSessionId(e.target.value)}>
          {sessions.map((s) => (
            <option key={s.id} value={s.id}>
              {s.title ?? "Untitled session"}
            </option>
          ))}
        </select>
      </div>

      <div className="flex flex-col gap-1.5">
        <Label htmlFor="schedule-name">Name</Label>
        <Input
          id="schedule-name"
          value={name}
          maxLength={100}
          onChange={(e) => setName(e.target.value)}
          placeholder="Morning check"
        />
      </div>

      <div className="flex flex-col gap-1.5">
        <Label htmlFor="schedule-prompt">Prompt</Label>
        <Textarea
          id="schedule-prompt"
          value={prompt}
          maxLength={10_000}
          rows={4}
          onChange={(e) => setPrompt(e.target.value)}
          placeholder="Check the open issues and summarize what changed since yesterday."
        />
      </div>

      <fieldset className="flex flex-col gap-1.5">
        <legend className="mb-1.5 text-sm font-medium">When</legend>
        <div className="grid grid-cols-2 border-t border-l">
          {KINDS.map((option) => (
            <button
              key={option.kind}
              type="button"
              aria-pressed={kind === option.kind}
              onClick={() => setKind(option.kind)}
              className={cn(
                "border-r border-b bg-card px-2.5 py-2 text-left text-sm text-muted-foreground transition-colors hover:bg-accent hover:text-foreground",
                "aria-pressed:bg-accent aria-pressed:text-foreground aria-pressed:shadow-[inset_2px_0_0_var(--primary)]",
              )}
            >
              {option.label}
            </button>
          ))}
        </div>
        <div className="flex items-center gap-2 pt-1">
          {(kind === "daily" || kind === "weekdays") && (
            <>
              <Label htmlFor="schedule-time" className="text-muted-foreground">
                At
              </Label>
              <Input
                id="schedule-time"
                type="time"
                value={time}
                onChange={(e) => setTime(e.target.value)}
                className="w-32 tabular-nums"
              />
            </>
          )}
          {kind === "interval" && (
            <>
              <Label htmlFor="schedule-every" className="text-muted-foreground">
                Every
              </Label>
              <Input
                id="schedule-every"
                type="number"
                min={1}
                value={every}
                onChange={(e) => setEvery(e.target.value)}
                className="w-20 tabular-nums"
              />
              <select
                aria-label="Unit"
                className={cn(selectClass, "w-28")}
                value={unit}
                onChange={(e) => setUnit(e.target.value as "minutes" | "hours")}
              >
                <option value="minutes">minutes</option>
                <option value="hours">hours</option>
              </select>
            </>
          )}
          {kind === "cron" && (
            <Input
              aria-label="Cron expression"
              value={expression}
              onChange={(e) => setExpression(e.target.value)}
              placeholder="minute hour day month weekday"
              className="font-mono"
            />
          )}
        </div>
        <p className="text-xs text-pretty text-muted-foreground">
          {kind === "cron"
            ? "Five fields: minute hour day-of-month month day-of-week, "
            : missing
              ? ""
              : `${describeFrequency(toFrequency(preset))}, `}
          {kind === "interval" ? "counted from when you save it." : `on your clock (${timezone}).`} At most every 5
          minutes.
        </p>
      </fieldset>

      {error && (
        <p role="alert" className="flex items-start gap-1.5 text-sm text-pretty text-destructive">
          <TriangleAlert className="mt-0.5 size-4 shrink-0" strokeWidth={1.75} />
          {error}
        </p>
      )}

      <DialogFooter>
        <Button type="button" variant="ghost" onClick={onCancel}>
          Cancel
        </Button>
        <Button type="submit" disabled={Boolean(missing) || pending}>
          {pending && <Loader2 className="animate-spin" data-icon="inline-start" />}
          {pending ? "Saving…" : "Create schedule"}
        </Button>
      </DialogFooter>
      {missing && (
        <p className="-mt-2 text-right text-xs text-muted-foreground" aria-live="polite">
          {missing}
        </p>
      )}
    </form>
  );
}
