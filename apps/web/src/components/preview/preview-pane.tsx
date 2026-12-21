"use client";

import { useQuery } from "@tanstack/react-query";
import { CircleSlash, ExternalLink, LoaderCircle, Moon, PlugZap, RotateCw, X } from "lucide-react";
import { type FormEvent, type ReactNode, useEffect, useState } from "react";

import { useOpenInNewTab } from "@/components/preview/preview-list";
import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import {
  type PreviewApp,
  PreviewRefusedError,
  fetchPreviewLink,
  previewKeys,
  usePreviews,
  useWakeForPreview,
} from "@/lib/api/previews";
import { cn } from "@/lib/utils";
import { ResizableAside } from "@/components/resizable-aside";

// What the pane is showing, named once so the header's label and the body's state always agree.
type PaneState = "asleep" | "refused" | "failed" | "stopped" | "opening" | "loading" | "live";

// The header's label for each state, and whether its dot pulses (working), stays grey (not running) or is red (failed).
const HEADER: Record<PaneState, { label: string; dot: "busy" | "idle" | "failed" }> = {
  asleep: { label: "Asleep", dot: "idle" },
  refused: { label: "Not answering", dot: "idle" },
  failed: { label: "Couldn't open", dot: "failed" },
  stopped: { label: "Stopped", dot: "idle" },
  opening: { label: "Opening", dot: "busy" },
  loading: { label: "Loading", dot: "busy" },
  live: { label: "Live", dot: "busy" },
};

// A link this close to expiring is replaced on the next reload, so a long session never hits a dead link.
const RENEW_BEFORE_MS = 10 * 60 * 1000;
// After this long without the page's load event, say that a dev server's first load can be slow.
const SLOW_LOAD_MS = 15_000;

// What the app's frame may do: run its script on its own origin (never ours), submit forms, open sandboxed
// popups and dialogs. No top navigation and no escaping the sandbox, so it can't take over or reach this page.
const FRAME_SANDBOX = "allow-scripts allow-same-origin allow-forms allow-popups allow-modals allow-downloads";

/** The right-hand pane showing one app running in the chat's workspace (ADR-061); keyed by port, so another app starts fresh. */
export function PreviewPane({ sessionId, app, onClose }: { sessionId: string; app: PreviewApp; onClose: () => void }) {
  const port = app.port;
  const previews = usePreviews(sessionId, true);
  const link = useQuery({
    queryKey: [...previewKeys.list(sessionId), "link", port],
    queryFn: () => fetchPreviewLink(sessionId, port),
    staleTime: Infinity,
    gcTime: 0,
    retry: (count, error) => !(error instanceof PreviewRefusedError) && count < 1,
  });
  const [path, setPath] = useState("/");
  const [typed, setTyped] = useState("/");
  // Bumped by Reload: remounts the frame (a cross-origin frame can't be told to reload).
  const [reloads, setReloads] = useState(0);
  const [loaded, setLoaded] = useState(false);
  const slow = useAfter(SLOW_LOAD_MS, !loaded, `${reloads}|${path}|${link.data?.url}`);
  const newTab = useOpenInNewTab(sessionId);

  const listed = previews.data?.status === "ready" ? previews.data.apps.some((a) => a.port === port) : null;
  const asleep = previews.data?.status === "asleep" ? previews.data.message : null;
  // It listened when the link was made and isn't listed now: it stopped (crashed, timed out, or was stopped).
  const stopped = link.isSuccess && listed === false;
  // The same order as the body's states below: the first that applies wins.
  const paneState: PaneState = asleep
    ? "asleep"
    : link.error instanceof PreviewRefusedError
      ? "refused"
      : link.isError
        ? "failed"
        : stopped
          ? "stopped"
          : link.isPending
            ? "opening"
            : loaded
              ? "live"
              : "loading";
  const header = HEADER[paneState];

  async function reload() {
    setLoaded(false);
    const expiresMs = (link.data?.expires_at ?? 0) * 1000;
    if (!link.data || link.isError || expiresMs - Date.now() < RENEW_BEFORE_MS) await link.refetch();
    void previews.refetch();
    setReloads((n) => n + 1);
  }

  function go(event: FormEvent) {
    event.preventDefault();
    const next = typed.trim().startsWith("/") ? typed.trim() : `/${typed.trim()}`;
    setTyped(next);
    setPath(next);
    setLoaded(false);
    setReloads((n) => n + 1);
  }

  let state: ReactNode = null;
  if (asleep) {
    state = <AsleepState sessionId={sessionId} message={asleep} onWoken={reload} />;
  } else if (link.error instanceof PreviewRefusedError) {
    state = (
      <StateView
        icon={PlugZap}
        title={`Port ${port} isn't answering`}
        detail="Start the app, then Retry. If you asked the agent to start it, it may still be starting up."
        action={<RetryButton busy={link.isFetching} onClick={reload} />}
      />
    );
  } else if (link.isError) {
    state = (
      <StateView
        icon={X}
        title="Couldn't open the preview"
        detail={link.error.message}
        action={<RetryButton busy={link.isFetching} onClick={reload} />}
      />
    );
  } else if (stopped) {
    state = (
      <StateView
        icon={CircleSlash}
        title="The app stopped"
        detail="Nothing listens on this port any more: it crashed, was stopped, or ran out of time (background commands stop after 30 minutes). Ask the agent to start it again."
        action={<RetryButton busy={previews.isFetching} onClick={reload} />}
      />
    );
  } else if (link.isPending) {
    state = <StateView icon={LoaderCircle} spin title="Opening the preview…" detail={`${app.label} on port ${port}`} />;
  }

  const src = link.data ? new URL(path, link.data.url).toString() : null;
  const host = link.data ? new URL(link.data.url).host : `port ${port}`;

  return (
    // The same widths as the Files panel, so the chat header fits the same way whichever panel is open (ADR-062's
    // icon-only rule); "Open in a new tab" is there for an app that needs more room.
    <ResizableAside
      panel="preview"
      id="preview-panel"
      aria-label={`Preview of ${app.label} on port ${port}`}
      className="hidden w-80 shrink-0 flex-col border-l bg-sidebar lg:flex xl:w-[22rem] min-[1700px]:w-[30rem]"
    >
      <header className="flex h-12 shrink-0 items-center gap-2 border-b px-4">
        <h2 className="truncate text-sm font-medium">{app.label}</h2>
        <span className="font-mono text-xs text-link tabular-nums">:{port}</span>
        <span className="flex items-center gap-1.5 font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
          <span
            className={cn(
              "size-1.5 rounded-full",
              header.dot === "busy" && "animate-pulse bg-primary motion-reduce:animate-none",
              header.dot === "idle" && "bg-muted-foreground",
              header.dot === "failed" && "bg-destructive",
            )}
            aria-hidden
          />
          {header.label}
        </span>
        <PaneButton label="Close the preview" onClick={onClose} className="-mr-2 ml-auto">
          <X />
        </PaneButton>
      </header>
      <form onSubmit={go} className="flex h-10 shrink-0 items-center gap-1 border-b px-2">
        <PaneButton label={link.isFetching ? "Getting a fresh link…" : "Reload the app"} onClick={reload}>
          <RotateCw className={cn(link.isFetching && "animate-spin")} />
        </PaneButton>
        <label className="flex h-7 min-w-0 flex-1 items-center border border-input bg-card font-mono text-xs focus-within:outline-2 focus-within:-outline-offset-1 focus-within:outline-ring">
          <span className="max-w-[45%] shrink-0 truncate pl-2 text-muted-foreground" title={host}>
            {app.label} :{port}
          </span>
          <span className="sr-only">Path in the app</span>
          <input
            value={typed}
            onChange={(e) => setTyped(e.target.value)}
            spellCheck={false}
            autoComplete="off"
            className="h-full min-w-0 flex-1 bg-transparent pr-2 pl-1 outline-none"
            aria-label="Path in the app; press Enter to go"
          />
        </label>
        <PaneButton
          label={newTab.pending ? "Opening…" : "Open in a new tab"}
          onClick={() => newTab.open(port, path)}
          disabled={newTab.pending}
        >
          {newTab.pending ? <LoaderCircle className="animate-spin" /> : <ExternalLink />}
        </PaneButton>
      </form>
      {newTab.error && (
        <p role="alert" className="border-b px-3 py-1.5 text-xs text-destructive">
          {newTab.error}
        </p>
      )}
      <div className="relative min-h-0 flex-1 bg-background">
        {src && !asleep && (
          <iframe
            key={`${src}|${reloads}`}
            src={src}
            title={`${app.label} on port ${port}`}
            sandbox={FRAME_SANDBOX}
            allow="clipboard-write"
            referrerPolicy="no-referrer"
            onLoad={() => setLoaded(true)}
            className={cn(
              "size-full border-0 bg-white transition-opacity duration-150",
              (!loaded || state !== null) && "opacity-0",
            )}
          />
        )}
        {state !== null ? (
          <div className="absolute inset-0 bg-background">{state}</div>
        ) : (
          !loaded && (
            <div className="absolute inset-0" role="status">
              <StateView
                icon={LoaderCircle}
                spin
                title="Loading the app…"
                detail={
                  slow
                    ? "Still loading. A dev server's first load can take a while as it compiles; Reload if it seems stuck."
                    : undefined
                }
              />
            </div>
          )
        )}
      </div>
      <p className="shrink-0 border-t px-3 py-1.5 text-[11.5px] text-pretty text-muted-foreground">
        Shown from this chat&apos;s computer on its own address, so the app can&apos;t see your agentspace sign-in.
      </p>
    </ResizableAside>
  );
}

// The sandbox sleeps: what that means for the app, and Wake.
function AsleepState({ sessionId, message, onWoken }: { sessionId: string; message: string; onWoken: () => void }) {
  const wake = useWakeForPreview(sessionId);
  return (
    <StateView
      icon={Moon}
      title="This chat's computer is asleep"
      detail={message}
      action={
        <div className="flex flex-col items-center gap-2">
          <Button size="sm" disabled={wake.isPending} onClick={() => wake.mutate(undefined, { onSuccess: onWoken })}>
            {wake.isPending ? <LoaderCircle className="animate-spin" /> : <Moon />}
            {wake.isPending ? "Waking… usually a few seconds" : "Wake it"}
          </Button>
          {wake.isError && (
            <p role="alert" className="text-xs text-pretty text-destructive">
              Couldn&apos;t wake it: {wake.error.message}
            </p>
          )}
        </div>
      }
    />
  );
}

// A centered state: icon, what happened, what to do, and an optional action.
function StateView({
  icon: Icon,
  title,
  detail,
  action,
  spin = false,
}: {
  icon: typeof X;
  title: string;
  detail?: string;
  action?: ReactNode;
  spin?: boolean;
}) {
  return (
    <div className="flex h-full flex-col items-center justify-center gap-2 px-8 text-center">
      <Icon
        className={cn("size-6 text-muted-foreground", spin && "animate-spin")}
        strokeWidth={1.75}
        aria-hidden
      />
      <p className="font-medium text-balance">{title}</p>
      {detail && <p className="max-w-sm text-xs text-pretty text-muted-foreground">{detail}</p>}
      {action && <div className="mt-2">{action}</div>}
    </div>
  );
}

// Retry for a state that may clear on its own (an app still starting, a link that failed): checks again.
function RetryButton({ busy, onClick }: { busy: boolean; onClick: () => void }) {
  return (
    <Button size="sm" variant="outline" disabled={busy} onClick={onClick}>
      {busy ? <LoaderCircle className="animate-spin" /> : <RotateCw />}
      {busy ? "Checking…" : "Retry"}
    </Button>
  );
}

// An icon button in the pane's bars, with a real tooltip.
function PaneButton({
  label,
  onClick,
  disabled,
  className,
  children,
}: {
  label: string;
  onClick: () => void;
  disabled?: boolean;
  className?: string;
  children: ReactNode;
}) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="icon-sm"
          aria-label={label}
          disabled={disabled}
          onClick={onClick}
          className={className}
        >
          {children}
        </Button>
      </TooltipTrigger>
      <TooltipContent side="bottom">{label}</TooltipContent>
    </Tooltip>
  );
}

// True once `ms` have passed while `active`, counted again whenever `key` changes.
function useAfter(ms: number, active: boolean, key: string): boolean {
  const [passed, setPassed] = useState<string | null>(null);
  useEffect(() => {
    if (!active) return;
    const timer = setTimeout(() => setPassed(key), ms);
    return () => clearTimeout(timer);
  }, [ms, active, key]);
  return active && passed === key;
}
