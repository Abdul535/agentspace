"use client";

import { Check, CircleCheck, Copy, KeyRound, Loader2, Plus, Trash2 } from "lucide-react";
import { type FormEvent, useEffect, useId, useRef, useState } from "react";

import { LoadError } from "@/components/load-error";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Waits } from "@/components/unsaved-changes";
import { ago } from "@/lib/ago";
import type { TodoKey, TodoKeyCreated } from "@/lib/api/client";
import { useCreateTodoKey, useDeleteTodoKey, useTodoKeys } from "@/lib/api/queries";

// The to-do list in the user's own coding agent (ADR-108): make a key, copy the setup, see what uses it, delete it.
// Shows nothing where this agentspace doesn't open its to-do server to the outside.
export function TodoKeys() {
  const create = useCreateTodoKey();
  const made = create.data;
  const list = useTodoKeys({ watchId: made?.id });
  const connected = list.data?.keys.some((key) => key.id === made?.id && key.last_used_at !== null) ?? false;
  const nameField = useRef<HTMLInputElement>(null);
  const returning = useRef(false);

  // Done takes the key's panel away; focus goes to the name field that takes its place, not to the page.
  useEffect(() => {
    if (!returning.current || made) return;
    returning.current = false;
    nameField.current?.focus();
  }, [made]);

  if (list.isError && !list.data) {
    return (
      <LoadError
        what="the keys for your coding agents"
        error={list.error}
        onRetry={() => void list.refetch()}
        retrying={list.isFetching}
      />
    );
  }
  if (!list.data?.url) return null;

  return (
    <section aria-labelledby="todo-keys" className="flex flex-col gap-4 border bg-card p-4">
      <div className="flex items-start gap-3">
        <KeyRound className="mt-0.5 size-4 shrink-0 text-muted-foreground" strokeWidth={1.75} aria-hidden />
        <div className="flex min-w-0 flex-col gap-1">
          <h2 id="todo-keys" className="text-sm font-medium">
            To-do list in your coding agent
          </h2>
          <p className="text-xs text-pretty text-muted-foreground">
            Connect Claude Code, Cursor or another MCP client to the same to-do list your agents here use. Make a key for
            each one, so you can delete one without breaking the others.
          </p>
        </div>
      </div>

      {made ? (
        <NewKey
          made={made}
          url={list.data.url}
          connected={connected}
          onDone={() => {
            returning.current = true;
            create.reset();
          }}
        />
      ) : (
        <CreateKey
          inputRef={nameField}
          pending={create.isPending}
          error={create.error?.message}
          onCreate={(name) => create.mutate(name)}
        />
      )}

      {list.data.keys.length > 0 && (
        <ul aria-label="Your keys" className="flex flex-col divide-y border-t">
          {list.data.keys.map((key) => (
            <KeyRow key={key.id} todoKey={key} />
          ))}
        </ul>
      )}
    </section>
  );
}

// The name of a new key and its button.
function CreateKey({
  inputRef,
  pending,
  error,
  onCreate,
}: {
  inputRef: React.RefObject<HTMLInputElement | null>;
  pending: boolean;
  error?: string;
  onCreate: (name: string) => void;
}) {
  const [name, setName] = useState("");
  const id = useId();
  const blank = name.trim() === "";

  function submit(event: FormEvent) {
    event.preventDefault();
    if (!blank && !pending) onCreate(name.trim());
  }

  return (
    <form onSubmit={submit} className="flex flex-col gap-1.5">
      <Label htmlFor={id} className="text-xs">
        Where will you use it?
      </Label>
      <div className="flex gap-2">
        <Input
          ref={inputRef}
          id={id}
          value={name}
          onChange={(event) => setName(event.target.value)}
          placeholder="Claude Code on my laptop"
          maxLength={60}
          autoComplete="off"
          aria-invalid={error ? true : undefined}
          aria-describedby={error ? `${id}-error` : undefined}
        />
        <Waits reason={pending ? "Making the key…" : blank ? "Type a name first" : null}>
          <Button type="submit" variant="outline" disabled={blank || pending}>
            {pending ? (
              <Loader2 className="animate-spin" data-icon="inline-start" />
            ) : (
              <Plus data-icon="inline-start" />
            )}
            Create key
          </Button>
        </Waits>
      </div>
      {error && (
        <p id={`${id}-error`} role="alert" className="text-xs text-pretty text-destructive">
          Couldn&apos;t make the key: {error}
        </p>
      )}
    </form>
  );
}

// A key just made, inside the setup each program wants. It can't be shown again, so it stays until Done.
function NewKey({
  made,
  url,
  connected,
  onDone,
}: {
  made: TodoKeyCreated;
  url: string;
  connected: boolean;
  onDone: () => void;
}) {
  const heading = useRef<HTMLHeadingElement>(null);
  // The form that had focus is gone; reading starts at what replaced it.
  useEffect(() => heading.current?.focus(), []);
  const header = `Authorization: Bearer ${made.key}`;
  const cursor = { mcpServers: { todos: { url, headers: { Authorization: `Bearer ${made.key}` } } } };

  return (
    <div className="flex flex-col gap-3 border border-primary/60 p-3">
      <div className="flex flex-col gap-1">
        <h3 ref={heading} tabIndex={-1} className="text-sm font-medium outline-none">
          Copy the setup for {made.name} now
        </h3>
        <p className="text-xs text-pretty text-muted-foreground">
          It has your key in it, and agentspace won&apos;t show the key again. Anyone who has it can read and change your
          to-dos, so don&apos;t share it or commit it.
        </p>
      </div>
      <Tabs defaultValue="claude">
        <TabsList aria-label="Program">
          <TabsTrigger value="claude">Claude Code</TabsTrigger>
          <TabsTrigger value="cursor">Cursor</TabsTrigger>
          <TabsTrigger value="other">Other</TabsTrigger>
        </TabsList>
        <TabsContent value="claude">
          <Snippet
            label="Run this in a terminal. It works in all your projects."
            text={`claude mcp add --scope user --transport http todos ${url} --header "${header}"`}
          />
        </TabsContent>
        <TabsContent value="cursor">
          <Snippet
            label="Put this in ~/.cursor/mcp.json. If the file has servers already, add only the “todos” part."
            text={JSON.stringify(cursor, null, 2)}
          />
        </TabsContent>
        <TabsContent value="other" className="flex flex-col gap-3">
          <Snippet label="Server URL (streamable HTTP)" text={url} />
          <Snippet label="Header" text={header} />
        </TabsContent>
      </Tabs>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p role="status" className="flex items-center gap-1.5 text-xs text-muted-foreground">
          {connected ? (
            <>
              <CircleCheck className="size-4 text-success" aria-hidden /> Connected. Try “add milk to my to-do list”.
            </>
          ) : (
            <>
              <Loader2 className="size-4 animate-spin" strokeWidth={1.75} aria-hidden /> Waiting for it to connect…
            </>
          )}
        </p>
        <Button size="sm" variant={connected ? "default" : "outline"} onClick={onDone}>
          Done
        </Button>
      </div>
    </div>
  );
}

// Text to paste elsewhere, with a Copy button that says whether it worked.
function Snippet({ label, text }: { label: string; text: string }) {
  const [copy, setCopy] = useState<"idle" | "copied" | "failed">("idle");
  useEffect(() => {
    if (copy !== "copied") return;
    const timer = setTimeout(() => setCopy("idle"), 2000);
    return () => clearTimeout(timer);
  }, [copy]);

  // `clipboard` is missing on a plain-http address other than localhost, so a throw counts as a failure too.
  async function onCopy() {
    try {
      await navigator.clipboard.writeText(text);
      setCopy("copied");
    } catch {
      setCopy("failed");
    }
  }

  return (
    <div className="flex flex-col gap-1.5">
      <div className="flex items-end justify-between gap-2">
        <span className="text-xs text-pretty text-muted-foreground">{label}</span>
        <Button size="xs" variant="outline" onClick={() => void onCopy()} aria-label={`Copy: ${label}`}>
          {copy === "copied" ? <Check data-icon="inline-start" /> : <Copy data-icon="inline-start" />}
          {copy === "copied" ? "Copied" : "Copy"}
        </Button>
      </div>
      <pre className="max-h-48 overflow-auto bg-muted px-2.5 py-2 font-mono text-xs break-all whitespace-pre-wrap">
        {text}
      </pre>
      {copy === "failed" && (
        <p role="alert" className="text-xs text-pretty text-destructive">
          Couldn&apos;t copy: your browser blocked it. Select the text above and copy it yourself.
        </p>
      )}
    </div>
  );
}

// One key: its name, its last characters, when it was last used, and Delete, which asks first.
function KeyRow({ todoKey }: { todoKey: TodoKey }) {
  const remove = useDeleteTodoKey();
  const [confirming, setConfirming] = useState(false);
  return (
    <li className="flex flex-col gap-2 py-3 last:pb-0">
      <div className="flex items-center justify-between gap-3">
        <div className="flex min-w-0 flex-col gap-0.5">
          <span className="truncate text-sm font-medium" title={todoKey.name}>
            {todoKey.name}
          </span>
          <span className="text-xs text-muted-foreground">
            <span className="font-mono">todo_…{todoKey.hint}</span> ·{" "}
            {todoKey.last_used_at ? `Used ${ago(todoKey.last_used_at)}` : "Not used yet"}
          </span>
        </div>
        {!confirming && (
          <Button
            variant="ghost"
            size="sm"
            className="text-muted-foreground hover:text-destructive"
            onClick={() => {
              remove.reset();
              setConfirming(true);
            }}
            aria-label={`Delete the key ${todoKey.name}`}
          >
            <Trash2 data-icon="inline-start" />
            Delete
          </Button>
        )}
      </div>
      {confirming && (
        <div className="flex flex-wrap items-center justify-end gap-2">
          <span className="mr-auto text-xs text-pretty text-muted-foreground">
            Delete this key? Whatever uses it stops reaching your to-dos at once. The to-dos stay.
          </span>
          {/* Focus starts on the safe choice, so the Delete button it replaced doesn't drop it to the page. */}
          <Button variant="ghost" size="sm" onClick={() => setConfirming(false)} disabled={remove.isPending} autoFocus>
            Cancel
          </Button>
          <Button
            variant="destructive"
            size="sm"
            disabled={remove.isPending}
            onClick={() => remove.mutate(todoKey.id)}
          >
            {remove.isPending && <Loader2 className="animate-spin" data-icon="inline-start" />}
            {remove.isPending ? "Deleting…" : "Delete key"}
          </Button>
        </div>
      )}
      {remove.isError && (
        <p role="alert" className="text-xs text-pretty text-destructive">
          Couldn&apos;t delete it: {remove.error.message}
        </p>
      )}
    </li>
  );
}
