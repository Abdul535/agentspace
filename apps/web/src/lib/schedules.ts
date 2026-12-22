// Scheduled runs in words (ADR-046): the form's presets as the API's frequency, and a schedule's timing and results as text.
import type { Frequency, ScheduleFire } from "@/lib/api/client";

/** What the form offers; all but "interval" become a cron expression. */
export type Preset =
  | { kind: "interval"; every: number; unit: "minutes" | "hours" }
  | { kind: "daily"; time: string }
  | { kind: "weekdays"; time: string }
  | { kind: "cron"; expression: string };

// "09:30" → cron's minute and hour fields; a malformed time is caught by the form before this.
function at(time: string): string {
  const [hour, minute] = time.split(":").map(Number);
  return `${minute} ${hour}`;
}

/** The frequency the API stores for a preset. */
export function toFrequency(preset: Preset): Frequency {
  switch (preset.kind) {
    case "interval":
      return { type: "interval", minutes: preset.every * (preset.unit === "hours" ? 60 : 1) };
    case "daily":
      return { type: "cron", expression: `${at(preset.time)} * * *` };
    case "weekdays":
      return { type: "cron", expression: `${at(preset.time)} * * 1-5` };
    case "cron":
      return { type: "cron", expression: preset.expression.trim() };
  }
}

const pad = (n: number) => String(n).padStart(2, "0");

/** How often it runs, in words: the presets read back, any other cron shown as itself. */
export function describeFrequency(frequency: Frequency): string {
  if (frequency.type === "interval") {
    const m = frequency.minutes;
    if (m % 60 === 0) return m === 60 ? "Every hour" : `Every ${m / 60} hours`;
    return `Every ${m} minutes`;
  }
  const match = /^(\d{1,2}) (\d{1,2}) \* \* (\*|1-5)$/.exec(frequency.expression);
  if (match) {
    const time = `${pad(Number(match[2]))}:${pad(Number(match[1]))}`;
    return match[3] === "*" ? `Every day at ${time}` : `Weekdays at ${time}`;
  }
  return `Cron ${frequency.expression}`;
}

/** How long after its time each schedule may start, at a moment of its own; in step with the API's `SPREAD` (ADR-084). */
export const SPREAD_MINUTES = 5;

// Midnight of the day `d` falls on, in the browser's zone, as a number to compare days by.
const dayOf = (d: Date) => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();

// A moment's day in words ("Today", "Tomorrow", "Mon 12 Jan,") and its time ("09:00"), in the browser's zone.
function whenParts(iso: string, now: Date): { day: string; time: string } {
  const date = new Date(iso);
  const time = date.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
  const days = Math.round((dayOf(date) - dayOf(now)) / 86_400_000);
  if (days === 0) return { day: "Today", time };
  if (days === 1) return { day: "Tomorrow", time };
  if (days === -1) return { day: "Yesterday", time };
  const label = date.toLocaleDateString(undefined, { weekday: "short", day: "numeric", month: "short" });
  return { day: `${label},`, time };
}

/** A moment as "Today 09:00", "Tomorrow 09:00" or "Mon 12 Jan, 09:00", in the browser's zone. */
function formatWhen(iso: string, now = new Date()): string {
  const { day, time } = whenParts(iso, now);
  return `${day} ${time}`;
}

/** A schedule's time as "Today around 09:00": its runs start at their own moment a few minutes after it (ADR-084). */
export function formatAround(iso: string, now = new Date()): string {
  const { day, time } = whenParts(iso, now);
  return `${day} around ${time}`;
}

/** The exact moment a run starts or started, for after "Starts": "at 09:03" on its time's day, else "tomorrow 00:02". */
export function formatExactly(iso: string, due: string, now = new Date()): string {
  if (dayOf(new Date(iso)) === dayOf(new Date(due))) return `at ${whenParts(iso, now).time}`;
  return formatWhen(iso, now).replace(/^(Today|Tomorrow|Yesterday)/, (word) => word.toLowerCase());
}

/** How a fire went: a short label, a tone for its colour, and the reason when there is one. */
export type FireResult = { label: string; tone: "ok" | "busy" | "warn" | "error"; detail?: string };

// A fire's outcome, then its run's status, as one label, tone and reason.
export function fireResult(fire: ScheduleFire): FireResult {
  const detail = fire.detail ?? undefined;
  switch (fire.outcome) {
    case "firing":
      return { label: "Starting", tone: "busy" };
    case "skipped":
      return { label: "Skipped", tone: "warn", detail };
    case "failed":
      return { label: "Failed", tone: "error", detail };
    case "queued":
      break;
  }
  switch (fire.run_status) {
    case "queued":
      return { label: "Queued", tone: "busy" };
    case "running":
      return { label: "Running", tone: "busy" };
    case "done":
      return { label: "Done", tone: "ok" };
    case "aborted":
      return { label: "Stopped", tone: "warn", detail: "This run was stopped." };
    case "interrupted":
      return { label: "Interrupted", tone: "warn", detail: "It was cut off when agentspace restarted; open the chat to continue it." };
    case "error":
      return { label: "Error", tone: "error", detail: "The run ended with an error; open the chat to see it." };
    default:
      return { label: "Started", tone: "ok" };
  }
}

/** The browser's IANA time zone, which new schedules are read in. */
export function browserTimeZone(): string {
  return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
}
