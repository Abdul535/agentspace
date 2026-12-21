"use client";

import { ArrowLeft, CircleAlert, CircleCheck, ExternalLink, KeyRound, Loader2, Trash2 } from "lucide-react";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { Suspense, useState } from "react";

import { LoadError } from "@/components/load-error";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { ProviderKey } from "@/lib/api/client";
import { useDeleteProviderKey, useProviderKeys, useSaveProviderKey } from "@/lib/api/queries";

// Where each provider hands out keys, for the "get a key" link.
const KEY_PAGES: Record<string, string> = {
  openrouter: "https://openrouter.ai/settings/keys",
  daytona: "https://app.daytona.io/dashboard/keys",
  tavily: "https://app.tavily.com/home",
};

// What a key looks like, for the field's placeholder.
const PLACEHOLDERS: Record<string, string> = { openrouter: "sk-or-v1-…", daytona: "dtn_…", tavily: "tvly-…" };

// What each kind of key is for: its state while missing, the hint under its field, and what removing it stops.
const PURPOSES: Record<ProviderKey["purpose"], { missing: string; badge: string; hint: string; remove: string }> = {
  model: {
    missing: "No key yet: your chats can't run.",
    badge: "Not set",
    hint: "Set a credit limit on it there to cap what the agent can spend.",
    remove: "Remove this key? Your chats can't run until you add one again.",
  },
  // Chatting works without it; everything that needs the agent's computer doesn't (ADR-072).
  sandbox: {
    missing: "No key yet: the agent can chat, but can't run commands or use files.",
    badge: "Not set",
    hint: "When you create it, allow write:sandboxes. Each chat's computer runs on your account and stops when idle.",
    remove:
      "Remove this key? The agent can't run commands or open its files until you add one again. The files stay in your Daytona account.",
  },
  // Only turns on `web_search` (ADR-045).
  search: {
    missing: "Optional. Without it, the agent's web search asks you to add one.",
    badge: "Not set",
    hint: "Used only for the agent's web search; the free plan covers light use.",
    remove: "Remove this key? The agent can't search the web until you add one again.",
  },
};

// The API keys page: one card per provider with the user's saved key, and add, replace and remove (ADR-026).
export function ProviderKeys() {
  const keys = useProviderKeys();

  return (
    <div className="mx-auto flex w-full max-w-2xl flex-col gap-6 p-6">
      <header className="flex flex-col gap-1">
        <h1 className="text-xl font-semibold tracking-tight text-balance">API keys</h1>
        <p className="text-sm text-pretty text-muted-foreground">
          Your chats run on your own accounts, so each provider bills you for what the agent uses. Keys are stored
          encrypted and never shown again after you save them.
        </p>
      </header>

      {keys.isPending && <Skeleton className="h-40 w-full" />}
      {keys.isError && (
        <LoadError what="your keys" error={keys.error} onRetry={() => void keys.refetch()} retrying={keys.isFetching} />
      )}
      <ul className="flex flex-col gap-3">
        {keys.data?.map((entry) => (
          <KeyCard key={entry.provider} entry={entry} />
        ))}
      </ul>
    </div>
  );
}

// One provider: the saved key's last four characters, a field to add or replace it, and remove.
function KeyCard({ entry }: { entry: ProviderKey }) {
  const save = useSaveProviderKey();
  const remove = useDeleteProviderKey();
  const [value, setValue] = useState("");
  const [confirming, setConfirming] = useState(false);
  const saved = entry.last4 !== null;
  const purpose = PURPOSES[entry.purpose];
  const fieldId = `key-${entry.provider}`;
  const keyPage = KEY_PAGES[entry.provider];
  const typed = value.trim().length;
  const canSave = typed >= 8 && !save.isPending;

  function submit() {
    if (!canSave) return;
    remove.reset();
    save.mutate({ provider: entry.provider, apiKey: value }, { onSuccess: () => setValue("") });
  }

  return (
    <li className="flex flex-col gap-4 border bg-card p-4">
      <div className="flex items-start justify-between gap-3">
        <div className="flex min-w-0 items-center gap-3">
          <span className="flex size-[34px] shrink-0 items-center justify-center border bg-muted">
            <KeyRound className="size-4" strokeWidth={1.75} />
          </span>
          <div className="flex min-w-0 flex-col gap-0.5">
            <span className="text-sm font-semibold">{entry.label}</span>
            {saved ? (
              <span className="text-xs text-muted-foreground">
                Saved{" "}
                {entry.updated_at && <time dateTime={entry.updated_at}>{formatDate(entry.updated_at)}</time>}
              </span>
            ) : (
              <span className="text-xs text-pretty text-muted-foreground">{purpose.missing}</span>
            )}
          </div>
        </div>
        {saved ? (
          <Badge variant="outline" className="font-mono" aria-label={`Saved key ending in ${entry.last4}`}>
            •••• {entry.last4}
          </Badge>
        ) : (
          <Badge variant={entry.purpose === "model" ? "destructive" : "outline"}>{purpose.badge}</Badge>
        )}
      </div>

      <form
        className="flex flex-col gap-2"
        onSubmit={(event) => {
          event.preventDefault();
          submit();
        }}
      >
        <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1">
          <Label htmlFor={fieldId}>{saved ? "Replace with a new key" : `Your ${entry.label} API key`}</Label>
          {keyPage && (
            <a
              href={keyPage}
              target="_blank"
              rel="noreferrer"
              className="inline-flex items-center gap-1 text-xs text-link underline-offset-4 hover:underline"
            >
              {saved ? "Manage keys" : "Get a key"} at {new URL(keyPage).host}
              <ExternalLink className="size-3" aria-hidden />
              <span className="sr-only">(opens in a new tab)</span>
            </a>
          )}
        </div>
        <div className="flex gap-2">
          <Input
            id={fieldId}
            type="password"
            autoComplete="off"
            spellCheck={false}
            placeholder={PLACEHOLDERS[entry.provider] ?? ""}
            value={value}
            onChange={(event) => {
              setValue(event.target.value);
              save.reset();
            }}
            className="font-mono"
            aria-describedby={`${fieldId}-hint`}
            aria-invalid={save.isError || undefined}
          />
          <Tooltip>
            {/* A span keeps the tooltip working: a disabled button gets no hover events. */}
            <TooltipTrigger asChild>
              <span tabIndex={canSave ? undefined : 0}>
                <Button type="submit" variant={saved ? "outline" : "default"} disabled={!canSave}>
                  {save.isPending && <Loader2 className="animate-spin" data-icon="inline-start" />}
                  {save.isPending ? "Checking…" : saved ? "Replace" : "Save key"}
                </Button>
              </span>
            </TooltipTrigger>
            <TooltipContent side="top">
              {save.isPending
                ? `Asking ${entry.label} whether the key works…`
                : canSave
                  ? `Checks the key with ${entry.label}, then saves it`
                  : typed > 0
                    ? "That's too short to be a key. Paste the whole key."
                    : "Paste a key first"}
            </TooltipContent>
          </Tooltip>
        </div>
        <p id={`${fieldId}-hint`} className="text-xs text-pretty text-muted-foreground">
          {purpose.hint}
          {/* A key of another account opens an empty computer: say so before they swap it. */}
          {entry.purpose === "sandbox" && saved && " Earlier chats' files stay in the account that made them."}
        </p>
        <SaveResult label={entry.label} save={save} />
      </form>

      {saved && (
        <div className="flex items-center justify-end gap-2 border-t pt-3">
          {confirming ? (
            <>
              <span className="mr-auto text-xs text-pretty text-muted-foreground">
                {purpose.remove}
              </span>
              {/* Focus starts on the safe choice, so the Remove button it replaced doesn't drop it to the page. */}
              <Button
                variant="ghost"
                size="sm"
                onClick={() => setConfirming(false)}
                disabled={remove.isPending}
                autoFocus
              >
                Cancel
              </Button>
              <Button
                variant="destructive"
                size="sm"
                disabled={remove.isPending}
                onClick={() => {
                  save.reset();
                  remove.mutate(entry.provider, { onSuccess: () => setConfirming(false) });
                }}
              >
                {remove.isPending && <Loader2 className="animate-spin" data-icon="inline-start" />}
                {remove.isPending ? "Removing…" : "Remove key"}
              </Button>
            </>
          ) : (
            <Button variant="ghost" size="sm" className="text-destructive" onClick={() => setConfirming(true)}>
              <Trash2 data-icon="inline-start" />
              Remove
            </Button>
          )}
        </div>
      )}
      {remove.isError && (
        <p role="alert" className="text-sm text-pretty text-destructive">
          Couldn&apos;t remove the key: {remove.error.message}
        </p>
      )}
    </li>
  );
}

// What the last save did: accepted, saved without a check, or refused (and why).
function SaveResult({ label, save }: { label: string; save: ReturnType<typeof useSaveProviderKey> }) {
  if (save.isError) {
    return (
      <p role="alert" className="flex items-start gap-1.5 text-sm text-pretty text-destructive">
        <CircleAlert className="mt-0.5 size-4 shrink-0" />
        <span>Couldn&apos;t save the key: {save.error.message}</span>
      </p>
    );
  }
  if (!save.isSuccess) return null;
  return (
    <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1">
      {save.data.checked ? (
        <p role="status" className="flex items-center gap-1.5 text-sm text-success">
          <CircleCheck className="size-4 shrink-0" />
          {label} accepted the key. Your chats use it from the next message.
        </p>
      ) : (
        <p role="status" className="flex items-start gap-1.5 text-sm text-muted-foreground">
          <CircleAlert className="mt-0.5 size-4 shrink-0" />
          Saved, but {label} couldn&apos;t be reached to check it. If a run fails, check the key here.
        </p>
      )}
      {/* Reading the URL needs a Suspense boundary in this Next.js version; it shows only after a save anyway. */}
      <Suspense fallback={null}>
        <BackToChat />
      </Suspense>
    </div>
  );
}

// A link back to the chat that sent the user here (`/keys?next=/sessions/<id>`); only a chat's own path is taken.
function BackToChat() {
  const next = useSearchParams().get("next");
  if (!next || !/^\/sessions\/[A-Za-z0-9-]+$/.test(next)) return null;
  return (
    <Link href={next} className="inline-flex items-center gap-1 text-sm text-link underline-offset-4 hover:underline">
      <ArrowLeft className="size-3.5" aria-hidden />
      Back to your chat
    </Link>
  );
}

// A saved time as a short local date, e.g. "Nov 21, 2026".
function formatDate(iso: string): string {
  return new Date(iso).toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
}
