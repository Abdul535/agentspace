"use client";

import { AppWindow, ExternalLink, LoaderCircle, PanelRight } from "lucide-react";
import { useState } from "react";

import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { useTasks } from "@/lib/api/queries";
import { type PreviewApp, fetchPreviewLink, usePreviews } from "@/lib/api/previews";
import { cn } from "@/lib/utils";

// The pane is a side panel, shown from the `lg` breakpoint up; below it, an app opens in a new tab instead.
const PANE_QUERY = "(min-width: 1024px)";

/** The apps listening in the chat's workspace (ADR-061), docked above the composer; one click shows one. */
export function PreviewList({
  sessionId,
  busy,
  openPort,
  onOpen,
}: {
  sessionId: string;
  busy: boolean;
  openPort: number | null;
  onOpen: (app: PreviewApp) => void;
}) {
  const tasks = useTasks(sessionId);
  // An app appears or stops while the agent works or a background command runs; an open pane watches its app.
  const live = busy || openPort !== null || (tasks.data?.some((t) => t.status === "running") ?? false);
  const previews = usePreviews(sessionId, live);
  const apps = previews.data?.status === "ready" ? previews.data.apps : [];
  // Nothing listening (or asleep, where nothing can listen): nothing to show, and no empty box flashing.
  if (apps.length === 0) return null;

  return (
    <section
      aria-label="Preview"
      className="mb-3 border bg-card text-sm motion-safe:animate-in motion-safe:fade-in motion-safe:slide-in-from-bottom-1 motion-safe:duration-200"
    >
      <div className="flex min-h-9 items-center gap-2 bg-muted px-3 py-1.5">
        <span className="font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">Preview</span>
        <span className="text-xs text-muted-foreground tabular-nums">
          {apps.length} app{apps.length === 1 ? "" : "s"} running
        </span>
        {previews.isError && <span className="text-xs text-destructive">Not updating</span>}
      </div>
      <p className="sr-only" aria-live="polite">
        {apps.map((a) => `${a.label} on port ${a.port}`).join(", ")}
      </p>
      <ul className="flex max-h-40 flex-col divide-y overflow-y-auto">
        {apps.map((app) => (
          <PreviewRow
            key={app.port}
            sessionId={sessionId}
            app={app}
            open={openPort === app.port}
            onOpen={() => onOpen(app)}
          />
        ))}
      </ul>
    </section>
  );
}

function PreviewRow({
  sessionId,
  app,
  open,
  onOpen,
}: {
  sessionId: string;
  app: PreviewApp;
  open: boolean;
  onOpen: () => void;
}) {
  const newTab = useOpenInNewTab(sessionId);

  function show() {
    if (window.matchMedia(PANE_QUERY).matches) onOpen();
    else newTab.open(app.port);
  }

  return (
    <li className="flex flex-col">
      <div className="flex items-center gap-1 px-1">
        <Tooltip>
          <TooltipTrigger asChild>
            <button
              type="button"
              onClick={show}
              aria-pressed={open}
              className={cn(
                "flex min-h-10 min-w-0 flex-1 items-center gap-2 px-2 text-left transition-colors duration-150 hover:bg-accent",
                open && "bg-accent shadow-[inset_2px_0_0_var(--primary)]",
              )}
            >
              <AppWindow className="size-4 shrink-0 text-muted-foreground" strokeWidth={1.75} aria-hidden />
              <span className="truncate font-medium">{app.label}</span>
              <span className="shrink-0 font-mono text-xs text-link tabular-nums">:{app.port}</span>
              {app.folder && (
                <span className="min-w-0 truncate font-mono text-xs text-muted-foreground">{app.folder}/</span>
              )}
              <span className="ml-auto hidden shrink-0 items-center gap-1 text-xs text-muted-foreground lg:flex">
                <PanelRight className="size-3.5" strokeWidth={1.75} aria-hidden />
                {open ? "Showing" : "Show"}
              </span>
            </button>
          </TooltipTrigger>
          <TooltipContent side="top">
            {open ? "Showing it beside the chat" : "See this app running, beside the chat"}
          </TooltipContent>
        </Tooltip>
        <Tooltip>
          <TooltipTrigger asChild>
            <button
              type="button"
              onClick={() => newTab.open(app.port)}
              disabled={newTab.pending}
              aria-label={`Open ${app.label} on port ${app.port} in a new tab`}
              className="flex size-10 shrink-0 items-center justify-center text-muted-foreground transition-[color,scale] duration-150 hover:text-foreground active:scale-[0.96] disabled:opacity-60"
            >
              {newTab.pending ? (
                <LoaderCircle className="size-4 animate-spin" strokeWidth={1.75} />
              ) : (
                <ExternalLink className="size-4" strokeWidth={1.75} />
              )}
            </button>
          </TooltipTrigger>
          <TooltipContent side="top">Open in a new tab. The link is private to you; don&apos;t share it.</TooltipContent>
        </Tooltip>
      </div>
      {newTab.error && (
        <p role="alert" className="px-3 pb-1.5 text-xs text-pretty text-destructive">
          {newTab.error}
        </p>
      )}
    </li>
  );
}

/** Opens an app in a new tab: the tab opens at once (so no popup blocker stops it), then gets its fresh link. */
export function useOpenInNewTab(sessionId: string) {
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function open(port: number, path = "/") {
    setError(null);
    const tab = window.open("", "_blank");
    if (tab) tab.opener = null; // the app can't reach back into this page
    setPending(true);
    try {
      const link = await fetchPreviewLink(sessionId, port);
      const url = new URL(path, link.url).toString();
      if (tab) tab.location.href = url;
      else window.open(url, "_blank", "noopener");
    } catch (err) {
      tab?.close();
      setError(err instanceof Error ? err.message : "Couldn't open the app.");
    } finally {
      setPending(false);
    }
  }

  return { open, pending, error };
}
