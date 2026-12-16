"use client";

import { CircleAlert, CircleCheck, ExternalLink, LayoutGrid, Loader2, RotateCw, Search, Unplug } from "lucide-react";
import { useEffect, useState } from "react";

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
  const [waiting, setWaiting] = useState<Record<string, string>>({});

  // Coming back from Composio's tab is when a sign-in has most likely finished: look again then.
  useEffect(() => {
    if (Object.keys(waiting).length === 0) return;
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
          You sign in on Composio&apos;s page; the agent still asks before it does anything in an app.
        </p>
      </header>

      {notConfigured && (
        <Alert>
          <AlertTitle>Composio isn&apos;t set up</AlertTitle>
          <AlertDescription className="text-pretty">
            Apps are connected through Composio. Set <code className="font-mono">COMPOSIO_API_KEY</code> to a project
            key (it starts with <code className="font-mono">ak_</code>) in <code className="font-mono">apps/api/.env</code>{" "}
            and restart the API.
          </AlertDescription>
        </Alert>
      )}
      {first && !notConfigured && !first.mcp_enabled && (
        <Alert>
          <AlertTitle>MCP is off</AlertTitle>
          <AlertDescription className="text-pretty">
            You can connect apps, but the agent gets them only once{" "}
            <code className="font-mono">AGENTSPACE_ENABLE_MCP=true</code> is set in{" "}
            <code className="font-mono">apps/api/.env</code> and the API restarted.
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

      {!searching && mine.length > 0 && (
        <section className="flex flex-col gap-2" aria-labelledby="apps-connected">
          <h2 id="apps-connected" className="font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
            Connected <span className="tabular-nums">· {mine.length}</span>
          </h2>
          <ul className="grid grid-cols-1 gap-px border bg-border sm:grid-cols-2">{mine.map(card)}</ul>
        </section>
      )}

      {all.isError && (
        <Alert variant="destructive">
          <CircleAlert />
          <AlertTitle>Can&apos;t load apps</AlertTitle>
          <AlertDescription className="flex flex-col items-start gap-2">
            <span className="text-pretty">{all.error.message}</span>
            <Button variant="outline" size="sm" onClick={() => void all.refetch()} disabled={all.isFetching}>
              <RotateCw data-icon="inline-start" className={all.isFetching ? "animate-spin" : undefined} />
              Try again
            </Button>
          </AlertDescription>
        </Alert>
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
            <ul className="grid grid-cols-1 gap-px border bg-border sm:grid-cols-2" aria-label="Loading apps">
              {Array.from({ length: 8 }, (_, index) => (
                <li key={index} className="flex items-center gap-3 bg-card p-3">
                  <Skeleton className="size-9 shrink-0" />
                  <div className="flex flex-1 flex-col gap-1.5">
                    <Skeleton className="h-3.5 w-24" />
                    <Skeleton className="h-3 w-40" />
                  </div>
                </li>
              ))}
            </ul>
          ) : apps.length === 0 ? (
            <div className="flex flex-col items-center gap-2 border border-dashed p-10 text-center">
              <LayoutGrid className="text-muted-foreground" strokeWidth={1.5} />
              <p className="text-sm text-muted-foreground">No apps match &ldquo;{search}&rdquo;.</p>
              <p className="text-xs text-pretty text-muted-foreground">Try a shorter name, such as &ldquo;git&rdquo;.</p>
            </div>
          ) : (
            <ul className="grid grid-cols-1 gap-px border bg-border sm:grid-cols-2">{apps.map(card)}</ul>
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

// One app: its logo, name and what it is, and connect, waiting for sign-in, or connected with disconnect.
function AppCard({
  app,
  waitingUrl,
  onWaiting,
  onRecheck,
}: {
  app: ComposioApp;
  waitingUrl: string | undefined;
  onWaiting: (url: string) => void;
  onRecheck: () => void;
}) {
  const connect = useConnectComposioApp();
  const disconnect = useDisconnectComposioApp();
  const [blocked, setBlocked] = useState(false);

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
    if (window.confirm(`Disconnect ${app.name}? The agent can't use it until you connect it again.`)) {
      disconnect.mutate(app.slug);
    }
  }

  return (
    <li className="flex flex-col gap-2 bg-card p-3 sm:last:odd:col-span-2">
      <div className="flex items-center gap-3">
        <AppLogo app={app} />
        <div className="flex min-w-0 flex-1 flex-col">
          <span className="truncate text-sm font-medium">{app.name}</span>
          {app.description && (
            <span className="line-clamp-1 text-xs text-muted-foreground" title={app.description}>
              {app.description}
            </span>
          )}
        </div>
        {app.no_auth ? (
          <Tooltip>
            <TooltipTrigger asChild>
              <span tabIndex={0} className="shrink-0 text-xs text-muted-foreground">
                No sign-in
              </span>
            </TooltipTrigger>
            <TooltipContent side="top">Works without an account, so there&apos;s nothing to connect.</TooltipContent>
          </Tooltip>
        ) : app.connected ? (
          <div className="flex shrink-0 items-center gap-1">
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
                  disabled={disconnect.isPending}
                  onClick={startDisconnect}
                >
                  {disconnect.isPending ? <Loader2 className="animate-spin" /> : <Unplug />}
                </Button>
              </TooltipTrigger>
              <TooltipContent side="top">{disconnect.isPending ? "Disconnecting…" : `Disconnect ${app.name}`}</TooltipContent>
            </Tooltip>
          </div>
        ) : (
          <Button variant="outline" size="sm" className="shrink-0" disabled={connect.isPending} onClick={startConnect}>
            {connect.isPending && <Loader2 className="animate-spin" data-icon="inline-start" />}
            {waitingUrl ? "Connect again" : "Connect"}
          </Button>
        )}
      </div>
      {waitingUrl && !app.connected && (
        <div role="status" className="flex flex-wrap items-center gap-x-3 gap-y-1 bg-muted/50 px-2 py-1.5 text-xs">
          <span className="flex items-center gap-1.5 text-muted-foreground">
            <Loader2 className="size-3.5 animate-spin" strokeWidth={1.75} />
            {blocked ? "Your browser blocked the new tab." : "Waiting for you to sign in on Composio's page…"}
          </span>
          <a
            href={waitingUrl}
            target="_blank"
            rel="noopener noreferrer"
            className="flex items-center gap-1 text-link underline-offset-2 hover:underline"
          >
            Open sign-in page
            <ExternalLink className="size-3" strokeWidth={1.75} />
          </a>
          <button type="button" className="text-link underline-offset-2 hover:underline" onClick={onRecheck}>
            Check again
          </button>
        </div>
      )}
      {connect.error && (
        <p role="alert" className="text-xs text-pretty text-destructive">
          Couldn&apos;t start the sign-in: {connect.error.message}
        </p>
      )}
      {disconnect.error && (
        <p role="alert" className="text-xs text-pretty text-destructive">
          Couldn&apos;t disconnect: {disconnect.error.message}
        </p>
      )}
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
