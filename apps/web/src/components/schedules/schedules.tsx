"use client";

import { CalendarClock, ChevronRight, CircleAlert, Clock, Loader2, Pause, Play, Plus, Trash2 } from "lucide-react";
import Link from "next/link";
import { useState } from "react";

import { LoadError } from "@/components/load-error";
import { NewSessionButton } from "@/components/new-session-button";
import { ScheduleForm } from "@/components/schedules/schedule-form";
import { Button } from "@/components/ui/button";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { Skeleton } from "@/components/ui/skeleton";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { Waits } from "@/components/unsaved-changes";
import type { Schedule, ScheduleCreate, ScheduleFire } from "@/lib/api/client";
import {
  useCreateSchedule,
  useDeleteSchedule,
  useScheduleFires,
  useSchedules,
  useSessionList,
  useSetScheduleStatus,
} from "@/lib/api/queries";
import {
  describeFrequency,
  type FireResult,
  fireResult,
  formatAround,
  formatExactly,
  SPREAD_MINUTES,
} from "@/lib/schedules";
import { cn } from "@/lib/utils";

// The schedules page (ADR-046): each schedule with its next run and last result, pause/resume, delete and history.
export function Schedules() {
  const schedules = useSchedules();
  // The sidebar's list, already loaded: its most recent chat that can be scheduled is the form's first pick.
  const chats = useSessionList("");
  // A group can't be scheduled (ADR-110).
  const firstChat = chats.data?.find((chat) => chat.kind !== "group");
  const create = useCreateSchedule();
  const [adding, setAdding] = useState(false);

  // No chat to run a schedule on yet: the empty state offers to start one. Older ones may still be there to load.
  const needsChat = chats.isSuccess && !firstChat && !chats.hasNextPage;
  // Why "New schedule" can't be pressed yet; undefined when it can.
  const addBlocked = chats.isPending
    ? "Loading your chats…"
    : chats.isError && !chats.data
      ? `Couldn't load your chats, so there's none to pick: ${chats.error.message}`
      : needsChat
        ? chats.data.length > 0
          ? "Groups can't be scheduled yet. Start a chat with one agent first, by sending it a message."
          : "Start a chat first, by sending it a message: a schedule sends its prompt to one."
        : undefined;

  function openForm() {
    create.reset();
    setAdding(true);
  }

  function onCreate(body: ScheduleCreate) {
    create.mutate(body, { onSuccess: () => setAdding(false) });
  }

  return (
    <div className="mx-auto flex w-full max-w-3xl flex-col gap-6 p-6">
      <header className="flex items-start justify-between gap-4">
        <div className="flex flex-col gap-1">
          <h1 className="text-xl font-semibold tracking-tight text-balance">Schedules</h1>
          <p className="text-sm text-pretty text-muted-foreground">
            Prompts that run in a chat by themselves, on a timer. If the chat is still busy when one is due, that
            time is skipped. A schedule pauses itself after 3 failed runs in a row.
          </p>
        </div>
        <Tooltip>
          {/* A span keeps the tooltip working: a disabled button gets no hover events. */}
          <TooltipTrigger asChild>
            <span tabIndex={addBlocked ? 0 : undefined}>
              <Button onClick={openForm} disabled={Boolean(addBlocked)}>
                <Plus data-icon="inline-start" />
                New schedule
              </Button>
            </span>
          </TooltipTrigger>
          {addBlocked && <TooltipContent side="bottom">{addBlocked}</TooltipContent>}
        </Tooltip>
      </header>

      {schedules.isPending && (
        <div className="flex flex-col gap-3" aria-busy="true" aria-label="Loading schedules">
          <Skeleton className="h-28 w-full" />
          <Skeleton className="h-28 w-full" />
        </div>
      )}
      {schedules.isError && (
        <LoadError
          what="your schedules"
          error={schedules.error}
          onRetry={() => void schedules.refetch()}
          retrying={schedules.isFetching}
        />
      )}
      {schedules.data?.length === 0 && <EmptyState blocked={addBlocked} needsChat={needsChat} onAdd={openForm} />}
      {schedules.data && schedules.data.length > 0 && (
        <ul className="flex flex-col gap-3">
          {schedules.data.map((schedule) => (
            <ScheduleCard key={schedule.id} schedule={schedule} />
          ))}
        </ul>
      )}

      <ScheduleForm
        open={adding}
        onOpenChange={setAdding}
        defaultChat={firstChat}
        pending={create.isPending}
        error={create.error?.message}
        onCreate={onCreate}
      />
    </div>
  );
}

// No schedules yet: what one is and how to make it, or how to start the chat it needs first.
function EmptyState({ blocked, needsChat, onAdd }: { blocked?: string; needsChat: boolean; onAdd: () => void }) {
  return (
    <div className="flex flex-col items-center gap-2 border border-dashed border-input p-10 text-center">
      <CalendarClock className="text-muted-foreground" strokeWidth={1.75} />
      <p className="text-sm font-medium">No schedules yet</p>
      <p className="max-w-sm text-xs text-pretty text-muted-foreground">
        {blocked ??
          "Make one to have a chat check something every morning, or every few hours, without you sending it."}
      </p>
      {needsChat && <NewSessionButton className="mt-2" />}
      {!blocked && (
        <Button variant="outline" size="sm" onClick={onAdd} className="mt-2">
          <Plus data-icon="inline-start" />
          New schedule
        </Button>
      )}
    </div>
  );
}

// The colour of a result's dot and label; one tone per kind of outcome, from the design tokens.
const TONE: Record<FireResult["tone"], string> = {
  ok: "bg-success",
  busy: "bg-link",
  warn: "bg-muted-foreground",
  error: "bg-destructive",
};

// A result as a dot and a word, with its reason on hover and focus when it has one.
function ResultLabel({ fire }: { fire: ScheduleFire }) {
  const result = fireResult(fire);
  const label = (
    <span className="inline-flex items-center gap-1.5">
      <span aria-hidden className={cn("size-1.5 shrink-0 rounded-full", TONE[result.tone])} />
      <span className={result.tone === "error" ? "text-destructive" : undefined}>{result.label}</span>
      {fire.late && <span className="text-muted-foreground">(late)</span>}
    </span>
  );
  const why = [result.detail, fire.late && "It ran late: the servers were down or busy at its time."]
    .filter(Boolean)
    .join(" ");
  if (!why) return label;
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span tabIndex={0} className="cursor-help underline decoration-dotted underline-offset-2">
          {label}
        </span>
      </TooltipTrigger>
      <TooltipContent side="top" className="max-w-xs text-pretty">
        {why}
      </TooltipContent>
    </Tooltip>
  );
}

// What a past fire did at its moment, for the time's tooltip: started its run, or only tried to.
function firedVerb(fire: ScheduleFire): string {
  return fire.outcome === "queued" || fire.outcome === "firing" ? "Started" : "Tried";
}

// A run's time as "Today around 09:00", with its exact moment on hover and focus and why the two differ:
// each schedule starts at its own moment a few minutes after its time (ADR-084).
function AroundTime({ due, at, verb, late }: { due: string; at: string; verb: string; late?: boolean }) {
  const why = late
    ? "It ran late: the servers were down or busy at its time."
    : `Each schedule starts at its own moment, up to ${SPREAD_MINUTES} minutes after its time, so schedules set for the same time don't all start at once.`;
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span tabIndex={0} className="cursor-help tabular-nums underline decoration-dotted underline-offset-2">
          {formatAround(due)}
        </span>
      </TooltipTrigger>
      <TooltipContent side="top" className="max-w-xs text-pretty">
        {verb} {formatExactly(at, due)}. {why}
      </TooltipContent>
    </Tooltip>
  );
}

// One schedule: name, chat, prompt, timing, last result, and its actions.
function ScheduleCard({ schedule }: { schedule: Schedule }) {
  const setStatus = useSetScheduleStatus();
  const remove = useDeleteSchedule();
  const [historyOpen, setHistoryOpen] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const paused = schedule.status === "paused";
  // Why Pause or Resume waits: another change to this schedule is on its way.
  const statusWaits = setStatus.isPending
    ? paused
      ? "Resuming it…"
      : "Pausing it…"
    : remove.isPending
      ? "Deleting it…"
      : null;

  return (
    <li className={cn("flex flex-col border bg-card", paused && "bg-card/60")}>
      <div className="flex items-start justify-between gap-3 p-3.5">
        <div className="flex min-w-0 flex-col gap-1">
          <div className="flex items-center gap-2">
            <span className="truncate text-[12.5px] font-semibold">{schedule.name}</span>
            {paused && (
              <span className="border border-input px-1.5 py-px font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
                Paused
              </span>
            )}
          </div>
          <Link
            href={`/sessions/${schedule.session_id}`}
            className="w-fit truncate text-xs text-link underline-offset-2 hover:underline"
          >
            {schedule.session_title ?? "Untitled chat"}
          </Link>
          <p className="line-clamp-2 text-sm text-pretty text-muted-foreground">{schedule.prompt}</p>
        </div>
        <div className="flex shrink-0 gap-1">
          <Waits reason={statusWaits}>
            <Button
              variant="ghost"
              size="sm"
              disabled={statusWaits !== null}
              onClick={() => setStatus.mutate({ id: schedule.id, status: paused ? "active" : "paused" })}
              aria-label={paused ? `Resume ${schedule.name}` : `Pause ${schedule.name}`}
            >
              {setStatus.isPending ? (
                <Loader2 className="animate-spin" data-icon="inline-start" />
              ) : paused ? (
                <Play data-icon="inline-start" />
              ) : (
                <Pause data-icon="inline-start" />
              )}
              {paused ? "Resume" : "Pause"}
            </Button>
          </Waits>
          {!confirming && (
            <Button
              variant="ghost"
              size="sm"
              className="text-muted-foreground hover:text-destructive"
              onClick={() => {
                remove.reset();
                setConfirming(true);
              }}
              aria-label={`Delete ${schedule.name}`}
            >
              <Trash2 data-icon="inline-start" />
              Delete
            </Button>
          )}
        </div>
      </div>
      {confirming && (
        <div className="flex flex-wrap items-center justify-end gap-2 border-t px-3.5 py-2.5">
          <span className="mr-auto text-xs text-pretty text-muted-foreground">
            Delete {schedule.name} and its history? Runs it already started keep going.
          </span>
          {/* Focus starts on the safe choice, so the Delete button it replaced doesn't drop it to the page. */}
          <Button variant="ghost" size="sm" onClick={() => setConfirming(false)} disabled={remove.isPending} autoFocus>
            Cancel
          </Button>
          <Button variant="destructive" size="sm" disabled={remove.isPending} onClick={() => remove.mutate(schedule.id)}>
            {remove.isPending && <Loader2 className="animate-spin" data-icon="inline-start" />}
            {remove.isPending ? "Deleting…" : "Delete schedule"}
          </Button>
        </div>
      )}

      {schedule.pause_reason && (
        <p role="status" className="flex items-start gap-1.5 border-t px-3.5 py-2 text-xs text-pretty text-destructive">
          <CircleAlert className="mt-px size-3.5 shrink-0" strokeWidth={1.75} />
          <span>
            {schedule.pause_reason} <span className="text-muted-foreground">Fix it, then press Resume.</span>
          </span>
        </p>
      )}
      {setStatus.isError && (
        <p role="alert" className="border-t px-3.5 py-2 text-xs text-pretty text-destructive">
          Couldn&apos;t {setStatus.variables.status === "paused" ? "pause" : "resume"} {schedule.name}:{" "}
          {setStatus.error.message}
        </p>
      )}
      {remove.isError && (
        <p role="alert" className="border-t px-3.5 py-2 text-xs text-pretty text-destructive">
          Couldn&apos;t delete {schedule.name}: {remove.error.message}
        </p>
      )}

      {/* Three facts in a row of shared-border cells: when, next, last. */}
      <dl className="grid grid-cols-3 border-t text-xs">
        <Fact label="Runs">
          <span title={schedule.timezone}>{describeFrequency(schedule.frequency)}</span>
        </Fact>
        <Fact label="Next run">
          {schedule.next_due_at && schedule.next_fire_at ? (
            <AroundTime due={schedule.next_due_at} at={schedule.next_fire_at} verb="Starts" />
          ) : (
            <span className="text-muted-foreground">Paused</span>
          )}
        </Fact>
        <Fact label="Last result" last>
          {schedule.last_fire ? (
            <span className="flex flex-wrap items-center gap-x-1.5">
              <ResultLabel fire={schedule.last_fire} />
              <span className="text-muted-foreground">
                <AroundTime
                  due={schedule.last_fire.due_at}
                  at={schedule.last_fire.fired_at}
                  verb={firedVerb(schedule.last_fire)}
                  late={schedule.last_fire.late}
                />
              </span>
            </span>
          ) : (
            <span className="text-muted-foreground">Hasn&apos;t run yet</span>
          )}
        </Fact>
      </dl>

      {schedule.last_fire && (
        <Collapsible open={historyOpen} onOpenChange={setHistoryOpen} className="border-t">
          <CollapsibleTrigger className="flex w-full items-center gap-1 px-3.5 py-2 text-xs text-muted-foreground transition-colors hover:bg-accent hover:text-foreground">
            <ChevronRight
              className={cn("size-3.5 transition-transform", historyOpen && "rotate-90")}
              strokeWidth={1.75}
            />
            Past runs
          </CollapsibleTrigger>
          <CollapsibleContent>
            <History scheduleId={schedule.id} sessionId={schedule.session_id} open={historyOpen} />
          </CollapsibleContent>
        </Collapsible>
      )}
    </li>
  );
}

// One labelled cell of the card's facts row: how often it runs, its next run, or its last result.
function Fact({ label, last, children }: { label: string; last?: boolean; children: React.ReactNode }) {
  return (
    <div className={cn("flex min-w-0 flex-col gap-0.5 px-3.5 py-2", !last && "border-r")}>
      <dt className="font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">{label}</dt>
      <dd className="min-w-0">{children}</dd>
    </div>
  );
}

// The schedule's past runs, newest first, each linking to the chat its reply is in.
function History({ scheduleId, sessionId, open }: { scheduleId: string; sessionId: string; open: boolean }) {
  const fires = useScheduleFires(scheduleId, open);
  const rows = fires.data?.pages.flatMap((page) => page.fires) ?? [];

  if (fires.isPending) {
    return (
      <div className="flex flex-col gap-1 px-3.5 pb-3" aria-busy="true">
        <Skeleton className="h-6 w-full" />
        <Skeleton className="h-6 w-full" />
      </div>
    );
  }
  if (fires.isError) {
    return (
      <div className="px-3.5 pb-3">
        <LoadError
          what="past runs"
          error={fires.error}
          onRetry={() => void fires.refetch()}
          retrying={fires.isFetching}
        />
      </div>
    );
  }
  return (
    <div className="px-3.5 pb-3">
      <table className="w-full border-collapse text-xs">
        <thead>
          <tr className="bg-muted text-left text-[11px] font-semibold text-muted-foreground">
            <th className="border px-2 py-1 font-semibold">When</th>
            <th className="border px-2 py-1 font-semibold">Result</th>
            <th className="border px-2 py-1 font-semibold">
              <span className="sr-only">Open</span>
            </th>
          </tr>
        </thead>
        <tbody>
          {rows.map((fire) => (
            <tr key={fire.id} className="transition-colors hover:bg-accent">
              <td className="border px-2 py-1">
                <AroundTime due={fire.due_at} at={fire.fired_at} verb={firedVerb(fire)} late={fire.late} />
              </td>
              <td className="border px-2 py-1">
                <ResultLabel fire={fire} />
                {fire.detail && <span className="block text-pretty text-muted-foreground">{fire.detail}</span>}
              </td>
              <td className="w-px border px-2 py-1 whitespace-nowrap">
                {fire.run_id ? (
                  <Link href={`/sessions/${sessionId}`} className="text-link underline-offset-2 hover:underline">
                    Open chat
                  </Link>
                ) : (
                  <span className="text-muted-foreground">No run</span>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {fires.hasNextPage && (
        <Button
          variant="ghost"
          size="sm"
          className="mt-2"
          disabled={fires.isFetchingNextPage}
          onClick={() => fires.fetchNextPage()}
        >
          {fires.isFetchingNextPage ? <Loader2 className="animate-spin" data-icon="inline-start" /> : <Clock data-icon="inline-start" />}
          {fires.isFetchingNextPage ? "Loading…" : "Older runs"}
        </Button>
      )}
    </div>
  );
}
