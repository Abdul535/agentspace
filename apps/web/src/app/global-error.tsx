"use client";

import * as Sentry from "@sentry/nextjs";
import { CircleAlert, RotateCw } from "lucide-react";
import { useEffect } from "react";

import { Button } from "@/components/ui/button";
import { sentryOptions } from "@/lib/sentry";

import { fontVariables } from "./fonts";
import "./globals.css";

// The last-resort page when rendering fails outside any smaller boundary; it replaces the root layout, so it
// draws its own document. It reports the error to Sentry and offers a way back.
export default function GlobalError({ error, retry }: { error: unknown; retry: () => void }) {
  useEffect(() => {
    Sentry.captureException(error);
  }, [error]);

  // This page usually replaces the document in the browser, where a <head> script wouldn't run: apply a saved
  // "light" choice here (theme-toggle.tsx stores it), as the root layout's script does before first paint.
  useEffect(() => {
    try {
      if (localStorage.getItem("theme") === "light") document.documentElement.classList.remove("dark");
    } catch {
      // Storage can be blocked (private mode); the page stays dark, the default.
    }
  }, []);

  // A server error reaches the browser as a generic message with a digest; the digest finds it in the server's logs.
  const digest = error instanceof Error && "digest" in error && error.digest ? String(error.digest) : null;

  return (
    <html lang="en" className={`${fontVariables} dark h-full antialiased`} suppressHydrationWarning>
      <head>
        <title>Something went wrong · agentspace</title>
      </head>
      <body className="flex h-dvh items-center justify-center border-t-3 border-t-primary p-4">
        <main role="alert" className="w-full max-w-sm border bg-card">
          <div className="flex items-center gap-2 border-b bg-muted px-3.5 py-2 font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
            <CircleAlert className="size-3.5 text-destructive" strokeWidth={1.75} />
            Error
          </div>
          <div className="flex flex-col gap-3 p-3.5">
            <h1 className="text-lg font-bold tracking-tight">Something went wrong</h1>
            <p className="text-pretty text-muted-foreground">
              This page hit an error it couldn&apos;t recover from.
              {sentryOptions.dsn ? " It has been reported to us." : null} Try again, and if it keeps happening, reload
              the page.
            </p>
            {digest ? (
              <p className="font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
                Error ID <span className="select-all normal-case">{digest}</span>
              </p>
            ) : null}
            <div className="flex gap-2">
              <Button onClick={retry}>
                <RotateCw data-icon="inline-start" />
                Try again
              </Button>
              <Button variant="outline" onClick={() => window.location.reload()}>
                Reload page
              </Button>
            </div>
          </div>
        </main>
      </body>
    </html>
  );
}
