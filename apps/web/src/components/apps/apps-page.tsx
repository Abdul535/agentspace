"use client";

import { CircleCheck, ExternalLink, LayoutGrid, Loader2, Search, Unplug } from "lucide-react";
import { type ReactNode, useEffect, useState } from "react";

import { LoadError } from "@/components/load-error";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Skeleton } from "@/components/ui/skeleton";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { ComposioApp } from "@/lib/api/client";
import { useComposioApps, useConnectComposioApp, useDisconnectComposioApp } from "@/lib/api/queries";

// The value after it stops changing for `ms`, so typing a search sends one request, not one per key.
function useDebounced<T>(value: T, ms: number): T {
  const [settled, setSettled] = useState(value);
  useEffect(() => {
    const timer = setTimeout(() => setSettled(value), ms);
    return () => clearTimeout(timer);
  }, [value, ms]);
  return settled;
}

// The Apps page: every app Composio connects, the user's connected ones first, with connect and disconnect (ADR-068).
export function AppsPage() {
  const [draft, setDraft] = useState("");
  const search = useDebounced(draft.trim(), 250);
  const all = useComposioApps({ search, connected: false });
  const connected = useComposioApps({ search: "", connected: true });
  // Apps whose sign-in tab was opened, with its address, until the list shows them connected.
  const [waiting, setWaiting] = useState<Record<string, string | undefined>>({});

  // Coming back from Composio's tab is when a sign-in has most likely finished: look again then.
  useEffect(() => {
    if (!Object.values(waiting).some(Boolean)) return;
    const recheck = () => {
      if (document.visibilityState === "visible") {
        void all.refetch();
        void connected.refetch();
      }
    };
    window.addEventListener("focus", recheck);
    document.addEventListener("visibilitychange", recheck);
    return () => {
      window.removeEventListener("focus", recheck);
      document.removeEventListener("visibilitychange", recheck);
    };
  }, [waiting, all, connected]);

  const first = all.data?.pages[0];
  const apps = all.data?.pages.flatMap((page) => page.apps) ?? [];
  const mine = connected.data?.pages.flatMap((page) => page.apps) ?? [];
  const notConfigured = first?.status === "not_configured";
  const searching = search !== "";

  const card = (app: ComposioApp) => (
    <AppCard
      key={app.slug}
      app={app}
      waitingUrl={app.connected ? undefined : waiting[app.slug]}
      onWaiting={(url) => setWaiting((now) => ({ ...now, [app.slug]: url }))}
      onRecheck={() => {
        void all.refetch();
        void connected.refetch();
      }}
    />
  );

  return (
    <div className="mx-auto flex w-full max-w-4xl flex-col gap-6 p-6">
      <header className="flex flex-col gap-1">
        <h1 className="text-xl font-semibold tracking-tight text-balance">Apps</h1>
        <p className="text-sm text-pretty text-muted-foreground">
          Connect the apps you use, such as GitHub, Gmail or Notion, and the agent can work with them in your chats.
          You sign in on Composio&apos;s page. In Ask first mode, the agent asks before it does anything in an app.
        </p>
      </header>

      {notConfigured && (
        <Alert>
          <AlertTitle>Apps aren&apos;t set up</AlertTitle>
          <AlertDescription className="text-pretty">
            Apps connect through Composio, which isn&apos;t set up on this agentspace yet. Whoever runs it can turn them
            on with <code className="font-mono">COMPOSIO_API_KEY</code>, a Composio project key that starts with{" "}
            <code className="font-mono">ak_</code>.
          </AlertDescription>
        </Alert>
      )}
      {first && !notConfigured && !first.mcp_enabled && (
        <Alert>
          <AlertTitle>The agent can&apos;t use apps yet</AlertTitle>
          <AlertDescription className="text-pretty">
            You can connect apps now. The agent gets them once whoever runs agentspace turns on MCP with{" "}
            <code className="font-mono">AGENTSPACE_ENABLE_MCP=true</code>.
          </AlertDescription>
        </Alert>
      )}

      {!notConfigured && (
        <div className="relative">
          <Search
            className="pointer-events-none absolute top-1/2 left-2.5 size-4 -translate-y-1/2 text-muted-foreground"
            strokeWidth={1.5}
          />
          <Input
            type="search"
            aria-label="Search apps"
            placeholder="Search apps"
            value={draft}
            onChange={(event) => setDraft(event.target.value)}
            className="pl-8"
          />
        </div>
      )}

      {/* Always one row tall, even when loading or empty, so connecting the first app doesn't push the list down. */}
      {!searching && !notConfigured && !all.isError && (
        <section className="flex flex-col gap-2" aria-labelledby="apps-connected" aria-busy={connected.isFetching}>
          <h2 id="apps-connected" className="font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
            Connected {connected.data && <span className="tabular-nums">· {mine.length}</span>}
          </h2>
          {connected.isPending ? (
            <AppGridSkeleton count={2} label="Loading connected apps" />
          ) : mine.length > 0 ? (
            <AppGrid>{mine.map(card)}</AppGrid>
          ) : connected.isError ? (
            <LoadError
              what="your connected apps"
              error={connected.error}
              onRetry={() => void connected.refetch()}
              retrying={connected.isFetching}
              className="min-h-15.5"
            />
          ) : (
            <div className="flex min-h-15.5 items-center gap-3 border border-dashed px-3 text-xs text-muted-foreground">
              No apps connected yet. Pick one below and it shows up here.
            </div>
          )}
        </section>
      )}

      {all.isError && (
        <LoadError what="the apps" error={all.error} onRetry={() => void all.refetch()} retrying={all.isFetching} />
      )}

      {!notConfigured && !all.isError && (
        <section className="flex flex-col gap-2" aria-labelledby="apps-all" aria-busy={all.isFetching}>
          <h2 id="apps-all" className="font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
            {searching ? "Results" : "All apps"}
            {first && (
              <span className="tabular-nums">
                {" "}
                · {first.total.toLocaleString()}
              </span>
            )}
          </h2>
          {all.isPending ? (
            <AppGridSkeleton count={8} label="Loading apps" />
          ) : apps.length === 0 ? (
            <div className="flex flex-col items-center gap-2 border border-dashed p-10 text-center">
              <LayoutGrid className="text-muted-foreground" strokeWidth={1.5} />
              <p className="text-sm text-muted-foreground">No apps match &ldquo;{search}&rdquo;.</p>
              <p className="text-xs text-pretty text-muted-foreground">Try a shorter name, such as &ldquo;git&rdquo;.</p>
            </div>
          ) : (
            <AppGrid>{apps.map(card)}</AppGrid>
          )}
          {all.hasNextPage && (
            <Button
              variant="outline"
              className="self-center"
              disabled={all.isFetchingNextPage}
              onClick={() => void all.fetchNextPage()}
            >
              {all.isFetchingNextPage && <Loader2 className="animate-spin" data-icon="inline-start" />}
              {all.isFetchingNextPage ? "Loading…" : "Show more"}
            </Button>
          )}
        </section>
      )}
    </div>
  );
}

// App cards in two columns; an odd last card keeps its size and an empty cell fills the space beside it.
function AppGrid({ children, label }: { children: ReactNode[]; label?: string }) {
  return (
    <ul className="grid grid-cols-1 gap-px border bg-border sm:grid-cols-2" aria-label={label}>
      {children}
      {children.length % 2 === 1 && <li aria-hidden className="hidden bg-card sm:block" />}
    </ul>
  );
}

// Placeholder cards, the same height as real ones.
function AppGridSkeleton({ count, label }: { count: number; label: string }) {
  return (
    <AppGrid label={label}>
      {Array.from({ length: count }, (_, index) => (
        <li key={index} className="flex items-center gap-3 bg-card p-3">
          <Skeleton className="size-9 shrink-0" />
          <div className="flex flex-1 flex-col gap-1.5">
            <Skeleton className="h-3.5 w-24" />
            <Skeleton className="h-3 w-40" />
          </div>
        </li>
      ))}
    </AppGrid>
  );
}

// One app: its logo, name and what it is, and connect, waiting for sign-in, or connected with disconnect.
// Every state fits the same box: one line under the name and a fixed-height control, so nothing on the page moves.
function AppCard({
  app,
  waitingUrl,
  onWaiting,
  onRecheck,
}: {
  app: ComposioApp;
  waitingUrl: string | undefined;
  onWaiting: (url: string | undefined) => void;
  onRecheck: () => void;
}) {
  const connect = useConnectComposioApp();
  const disconnect = useDisconnectComposioApp();
  const [blocked, setBlocked] = useState(false);
  // Asking "Disconnect?" in place of the card's line and control; only while the app is still connected.
  const [confirmingState, setConfirming] = useState(false);
  const confirming = confirmingState && app.connected;

  function startConnect() {
    // Opened now, inside the click, so a popup blocker allows it; pointed at Composio once we have the address.
    const tab = window.open("about:blank", "_blank");
    connect.mutate(app.slug, {
      onSuccess: (url) => {
        if (tab) {
          tab.opener = null;
          tab.location.href = url;
        }
        setBlocked(!tab);
        onWaiting(url);
      },
      onError: () => tab?.close(),
    });
  }

  function startDisconnect() {
    // That sign-in is over: without this the card would go back to waiting for it once disconnected.
    onWaiting(undefined);
    // Closed either way once it settles: a failure shows on the card's line, with the Disconnect button back.
    disconnect.mutate(app.slug, { onSettled: () => setConfirming(false) });
  }

  // Only the error for the action the card offers now: an old one no longer applies once the state changed.
  const error = app.connected
    ? disconnect.error && `Couldn't disconnect ${app.name}: ${disconnect.error.message}`
    : connect.error && `Couldn't start the sign-in: ${connect.error.message}`;

  return (
    <li
      className="flex items-center gap-3 bg-card p-3"
      // Escape answers "Disconnect?" with Cancel, like the button.
      onKeyDown={(event) => {
        if (confirming && event.key === "Escape" && !disconnect.isPending) setConfirming(false);
      }}
    >
      <AppLogo app={app} />
      <div className="flex min-w-0 flex-1 flex-col">
        <span className="truncate text-sm font-medium">{app.name}</span>
        {confirming ? (
          // Wraps rather than cutting off: the question has to be read before it's answered.
          <span role="status" className="text-xs text-pretty text-muted-foreground">
            {disconnect.isPending ? "Disconnecting…" : "Disconnect? The agent loses access to it."}
          </span>
        ) : error ? (
          <Tooltip>
            <TooltipTrigger asChild>
              <span role="alert" tabIndex={0} className="truncate text-xs text-destructive">
                {error}
              </span>
            </TooltipTrigger>
            <TooltipContent side="top">{error}</TooltipContent>
          </Tooltip>
        ) : waitingUrl ? (
          <div className="flex items-center gap-2 text-xs">
            <span role="status" className="truncate text-muted-foreground">
              {blocked ? "Your browser blocked the tab" : "Waiting for sign-in…"}
            </span>
            {!blocked && (
              <button
                type="button"
                className="shrink-0 text-link underline-offset-2 hover:underline"
                onClick={onRecheck}
              >
                Check again
              </button>
            )}
          </div>
        ) : (
          app.description && (
            <span className="truncate text-xs text-muted-foreground" title={app.description}>
              {app.description}
            </span>
          )
        )}
      </div>
      {/* At least as wide as its widest everyday control; the two-button question widens it for a moment. */}
      <div className="flex h-7 min-w-28 shrink-0 items-center justify-end gap-1">
        {confirming ? (
          <>
            {/* Focus starts on the safe choice, so the button it replaced doesn't drop it to the page. */}
            <Button variant="ghost" size="xs" onClick={() => setConfirming(false)} disabled={disconnect.isPending} autoFocus>
              Cancel
            </Button>
            <Button
              variant="destructive"
              size="xs"
              disabled={disconnect.isPending}
              onClick={startDisconnect}
              aria-label={`Disconnect ${app.name}`}
            >
              {disconnect.isPending && <Loader2 className="animate-spin" data-icon="inline-start" />}
              Disconnect
            </Button>
          </>
        ) : app.no_auth ? (
          <Tooltip>
            <TooltipTrigger asChild>
              <span tabIndex={0} className="text-xs text-muted-foreground">
                No sign-in
              </span>
            </TooltipTrigger>
            <TooltipContent side="top">Works without an account, so there&apos;s nothing to connect.</TooltipContent>
          </Tooltip>
        ) : app.connected ? (
          <>
            <span className="flex items-center gap-1 text-xs text-success">
              <CircleCheck className="size-3.5" strokeWidth={1.75} />
              Connected
            </span>
            <Tooltip>
              <TooltipTrigger asChild>
                <Button
                  variant="ghost"
                  size="icon-sm"
                  className="text-muted-foreground hover:text-destructive"
                  aria-label={`Disconnect ${app.name}`}
                  onClick={() => {
                    disconnect.reset();
                    setConfirming(true);
                  }}
                >
                  <Unplug />
                </Button>
              </TooltipTrigger>
              <TooltipContent side="top">{`Disconnect ${app.name}`}</TooltipContent>
            </Tooltip>
          </>
        ) : waitingUrl && blocked ? (
          // A plain link is never blocked; once it's clicked we're waiting like any other sign-in.
          <Button variant="outline" size="sm" className="w-full" asChild>
            <a href={waitingUrl} target="_blank" rel="noopener noreferrer" onClick={() => setBlocked(false)}>
              Open sign-in
              <ExternalLink data-icon="inline-end" />
            </a>
          </Button>
        ) : (
          <Button variant="outline" size="sm" className="w-full" disabled={connect.isPending} onClick={startConnect}>
            {connect.isPending && <Loader2 className="animate-spin" data-icon="inline-start" />}
            {connect.isPending ? "Opening…" : waitingUrl ? "Connect again" : "Connect"}
          </Button>
        )}
      </div>
    </li>
  );
}

// The app's logo on a light tile (most are drawn for white), or its first letter when it has none or it fails to load.
function AppLogo({ app }: { app: ComposioApp }) {
  const [failed, setFailed] = useState(false);
  if (!app.logo || failed) {
    return (
      <span
        aria-hidden
        className="flex size-9 shrink-0 items-center justify-center border bg-muted text-sm font-medium text-muted-foreground"
      >
        {app.name.slice(0, 1).toUpperCase()}
      </span>
    );
  }
  return (
    <span className="flex size-9 shrink-0 items-center justify-center border bg-white p-1.5">
      {/* A plain <img>: logos come from Composio's own host, and next/image would need it allow-listed for no gain. */}
      {/* eslint-disable-next-line @next/next/no-img-element */}
      <img src={app.logo} alt="" className="size-full object-contain" loading="lazy" onError={() => setFailed(true)} />
    </span>
  );
}
