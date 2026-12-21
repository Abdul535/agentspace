"use client";

import { CircleCheck, CircleX, Info, KeyRound, Loader2, LogIn, LogOut, X } from "lucide-react";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { Waits } from "@/components/unsaved-changes";
import type { McpServer, McpSignIn } from "@/lib/api/client";
import { useDisconnectMcpServer, useStartMcpSignIn } from "@/lib/api/queries";

// What each sign-in state tells the user, and what the button does next (ADR-047).
const STATES: Record<McpSignIn["status"], { title: string; detail: string; action: string }> = {
  needs_sign_in: {
    title: "Sign-in needed",
    detail:
      "This server asks you to sign in with your account there. Until you do, chats don't get its tools. You'll go to its sign-in page and come back here.",
    action: "Sign in",
  },
  connected: {
    title: "Signed in",
    detail: "Chats use your sign-in from their next message. Your tokens stay with agentspace and are refreshed for you.",
    action: "Sign in again",
  },
  expired: {
    title: "Sign-in expired",
    detail: "The server stopped accepting your sign-in (it ran out or was revoked). Sign in again to get its tools back.",
    action: "Sign in again",
  },
  error: {
    title: "Sign-in failed",
    detail: "The last sign-in didn't finish. Sign in again; if it keeps failing, the reason is below.",
    action: "Sign in again",
  },
};

// A remote server's sign-in: its state, what to do next, and Sign in, or Sign out after asking first.
export function SignInPanel({ server, signIn }: { server: McpServer; signIn: McpSignIn }) {
  const start = useStartMcpSignIn();
  const disconnect = useDisconnectMcpServer();
  const [confirming, setConfirming] = useState(false);
  const state = STATES[signIn.status];
  const connected = signIn.status === "connected";
  const failed = signIn.status === "expired" || signIn.status === "error";
  const blockedId = `sign-in-blocked-${server.id}`;
  // Why the buttons can't be pressed right now, on hover and focus; undefined when they can.
  const blocked = start.isPending
    ? "Opening the sign-in page…"
    : disconnect.isPending
      ? "Signing out…"
      : !server.enabled
        ? "Turn the server on first: chats don't use a server that's off."
        : undefined;

  return (
    <div
      className={`flex flex-col gap-2 border p-3 ${failed ? "border-destructive/40 bg-destructive/5" : "bg-muted/50"}`}
      role={failed ? "alert" : undefined}
    >
      <div className="flex items-start justify-between gap-3">
        <div className="flex min-w-0 flex-col gap-1">
          <span
            className={`flex items-center gap-1.5 text-sm font-medium ${failed ? "text-destructive" : ""}`}
          >
            {connected ? (
              <CircleCheck className="size-4 text-success" strokeWidth={1.75} />
            ) : failed ? (
              <CircleX className="size-4" strokeWidth={1.75} />
            ) : (
              <KeyRound className="size-4 text-muted-foreground" strokeWidth={1.75} />
            )}
            {state.title}
          </span>
          <p className="text-xs text-pretty text-muted-foreground">{state.detail}</p>
          {failed && signIn.error && <p className="text-sm text-pretty">{signIn.error}</p>}
        </div>
        <div className="flex shrink-0 gap-2">
          <Tooltip>
            {/* A span keeps the tooltip working: a disabled button gets no hover events. */}
            <TooltipTrigger asChild>
              <span tabIndex={blocked ? 0 : undefined}>
                <Button
                  variant={connected ? "ghost" : "outline"}
                  size="sm"
                  disabled={Boolean(blocked)}
                  aria-describedby={blocked ? blockedId : undefined}
                  onClick={() => start.mutate(server.id)}
                >
                  {start.isPending ? (
                    <Loader2 className="animate-spin" data-icon="inline-start" />
                  ) : (
                    <LogIn data-icon="inline-start" />
                  )}
                  {start.isPending ? "Opening…" : state.action}
                </Button>
              </span>
            </TooltipTrigger>
            <TooltipContent side="top" id={blocked ? blockedId : undefined}>
              {blocked ?? `Go to ${server.name}'s sign-in page; you come back here when it's done`}
            </TooltipContent>
          </Tooltip>
          {connected && !confirming && (
            <Waits reason={start.isPending ? "Opening the sign-in page…" : null}>
              <Button
                variant="ghost"
                size="sm"
                className="text-muted-foreground hover:text-destructive"
                disabled={start.isPending}
                onClick={() => {
                  disconnect.reset();
                  setConfirming(true);
                }}
              >
                <LogOut data-icon="inline-start" />
                Sign out
              </Button>
            </Waits>
          )}
        </div>
      </div>
      {connected && confirming && (
        <div className="flex flex-wrap items-center justify-end gap-2 border-t pt-2">
          <span className="mr-auto text-xs text-pretty text-muted-foreground">
            Sign out of {server.name}? Chats lose its tools until you sign in again.
          </span>
          {/* Focus starts on the safe choice, so the Sign out button it replaced doesn't drop it to the page. */}
          <Button variant="ghost" size="sm" onClick={() => setConfirming(false)} disabled={disconnect.isPending} autoFocus>
            Cancel
          </Button>
          <Button
            variant="destructive"
            size="sm"
            disabled={disconnect.isPending}
            onClick={() => disconnect.mutate(server.id, { onSuccess: () => setConfirming(false) })}
          >
            {disconnect.isPending ? (
              <Loader2 className="animate-spin" data-icon="inline-start" />
            ) : (
              <LogOut data-icon="inline-start" />
            )}
            {disconnect.isPending ? "Signing out…" : "Sign out"}
          </Button>
        </div>
      )}
      {start.error && (
        <p role="alert" className="text-sm text-pretty text-destructive">
          Couldn&apos;t start the sign-in: {start.error.message}
        </p>
      )}
      {disconnect.error && (
        <p role="alert" className="text-sm text-pretty text-destructive">
          Couldn&apos;t sign out: {disconnect.error.message}
        </p>
      )}
    </div>
  );
}

// What the provider's redirect back to /mcp says happened, as `?server=<id>&sign_in=<result>`.
const RESULTS: Record<string, { ok: boolean; text: (name: string) => string }> = {
  signed_in: { ok: true, text: (name) => `Signed in to ${name}. Its tools join your chats from their next message.` },
  cancelled: { ok: true, text: (name) => `Sign-in to ${name} was cancelled. Nothing changed.` },
  expired_link: {
    ok: false,
    text: () => "That sign-in link expired or was already used. Press Sign in on the server to start again.",
  },
  failed: { ok: false, text: (name) => `Sign-in to ${name} didn't finish. The reason is on its card below.` },
  wrong_browser: {
    ok: false,
    text: (name) =>
      `That sign-in to ${name} was started in another browser, so it wasn't used. Press Sign in here to start again.`,
  },
};

// The banner after coming back from a provider's sign-in page; dismissing it clears the URL.
export function SignInResultBanner({ servers }: { servers: McpServer[] | undefined }) {
  const params = useSearchParams();
  const router = useRouter();
  const pathname = usePathname();
  const result = RESULTS[params.get("sign_in") ?? ""];
  if (!result) return null;
  const name = servers?.find((s) => s.id === params.get("server"))?.name ?? "the server";

  return (
    <div
      role="status"
      aria-live="polite"
      className={`flex items-start gap-2 border p-3 text-sm ${result.ok ? "bg-muted/50" : "border-destructive/40 bg-destructive/5"}`}
    >
      {result.ok ? (
        <Info className="mt-0.5 size-4 shrink-0 text-muted-foreground" strokeWidth={1.75} />
      ) : (
        <CircleX className="mt-0.5 size-4 shrink-0 text-destructive" strokeWidth={1.75} />
      )}
      <p className="flex-1 text-pretty">{result.text(name)}</p>
      <Button
        variant="ghost"
        size="icon-sm"
        aria-label="Dismiss"
        onClick={() => router.replace(pathname, { scroll: false })}
      >
        <X />
      </Button>
    </div>
  );
}
