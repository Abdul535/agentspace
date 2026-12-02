"use client";

import { Globe, Plus, ShieldCheck, SquareTerminal, TriangleAlert, X } from "lucide-react";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import type { McpServer, McpServerCreate, McpServerUpdate } from "@/lib/api/client";
import { cn } from "@/lib/utils";

// How the server is reached: a command we start, or a remote URL we call (ADR-036).
type Kind = "stdio" | "http";

// One header row in the form; `saved` means the API holds a value we never get to see.
type HeaderRow = { key: number; name: string; value: string; saved: boolean };

// Arguments one per line, so spaces inside an argument need no quoting.
function parseArgs(text: string): string[] {
  return text
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean);
}

// `KEY=value` per line; the first `=` splits, so values may contain more.
function parseEnv(text: string): Record<string, string> | string {
  const env: Record<string, string> = {};
  for (const line of text.split("\n").map((l) => l.trim()).filter(Boolean)) {
    const at = line.indexOf("=");
    if (at <= 0) return `"${line}" needs the form KEY=value.`;
    env[line.slice(0, at).trim()] = line.slice(at + 1);
  }
  return env;
}

// The header rows as the API wants them; a saved header left blank is `null` ("keep its value").
function parseHeaders(rows: HeaderRow[]): Record<string, string | null> | string {
  const headers: Record<string, string | null> = {};
  for (const row of rows) {
    const name = row.name.trim();
    if (!name && !row.value) continue; // an empty row is ignored
    if (!name) return "Every header needs a name.";
    if (name in headers) return `The header "${name}" is listed twice.`;
    if (!row.value && !row.saved) return `The header "${name}" needs a value.`;
    headers[name] = row.value || null;
  }
  return headers;
}

// A dialog to add an MCP server (a command or a URL) or edit one; `server` set means edit.
export function McpServerForm({
  open,
  onOpenChange,
  server,
  pending,
  error,
  sandboxed,
  onCreate,
  onUpdate,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  server?: McpServer;
  pending: boolean;
  error?: string;
  sandboxed: boolean;
  onCreate: (body: McpServerCreate) => void;
  onUpdate: (change: McpServerUpdate) => void;
}) {
  // Keyed on the server so reopening for another one starts from its saved values.
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-lg">
        {open && (
          <FormBody
            key={server?.id ?? "new"}
            server={server}
            pending={pending}
            error={error}
            sandboxed={sandboxed}
            onCreate={onCreate}
            onUpdate={onUpdate}
          />
        )}
      </DialogContent>
    </Dialog>
  );
}

// The fields; state lives here so it resets each time the dialog opens.
function FormBody({
  server,
  pending,
  error,
  sandboxed,
  onCreate,
  onUpdate,
}: {
  server?: McpServer;
  pending: boolean;
  error?: string;
  sandboxed: boolean;
  onCreate: (body: McpServerCreate) => void;
  onUpdate: (change: McpServerUpdate) => void;
}) {
  const [kind, setKind] = useState<Kind>(server?.transport ?? "stdio");
  const [name, setName] = useState(server?.name ?? "");
  const [command, setCommand] = useState(server?.command ?? "");
  const [args, setArgs] = useState(server?.args.join("\n") ?? "");
  const [env, setEnv] = useState(
    Object.entries(server?.env ?? {})
      .map(([k, v]) => `${k}=${v}`)
      .join("\n"),
  );
  const [url, setUrl] = useState(server?.url ?? "");
  const [headers, setHeaders] = useState<HeaderRow[]>(() =>
    (server?.header_names ?? []).map((name, key) => ({ key, name, value: "", saved: true })),
  );
  const [localError, setLocalError] = useState<string>();

  function submit(event: React.FormEvent) {
    event.preventDefault();
    if (kind === "http") {
      const parsed = parseHeaders(headers);
      if (typeof parsed === "string") return setLocalError(parsed);
      setLocalError(undefined);
      if (server) return onUpdate({ name: name.trim(), url: url.trim(), headers: parsed });
      // A new server has nothing saved, so every value is set (parseHeaders made sure).
      const values = Object.fromEntries(Object.entries(parsed).map(([k, v]) => [k, v ?? ""]));
      return onCreate({ name: name.trim(), url: url.trim(), headers: values, args: [], env: {}, enabled: true });
    }
    const parsedEnv = parseEnv(env);
    if (typeof parsedEnv === "string") return setLocalError(parsedEnv);
    setLocalError(undefined);
    const body = { name: name.trim(), command: command.trim(), args: parseArgs(args), env: parsedEnv };
    if (server) onUpdate(body);
    else onCreate({ ...body, headers: {}, enabled: true });
  }

  const shown = localError ?? error;
  return (
    <form onSubmit={submit} className="flex flex-col gap-4">
      <DialogHeader>
        <DialogTitle>{server ? `Edit ${server.name}` : "Add MCP server"}</DialogTitle>
        <DialogDescription className="text-pretty">
          {kind === "http"
            ? "A server already running on the internet. Our server connects to its URL; nothing about it reaches a session's computer."
            : sandboxed
              ? "A program started inside each session's own computer, once per session, with the session's files as its working folder."
              : "A local server the API starts as a process, once per session, in that session's workspace."}
        </DialogDescription>
      </DialogHeader>
      {/* The kind is chosen once; an edit keeps it, since a command and a URL need different fields. */}
      {!server && <KindPicker kind={kind} onChange={setKind} />}
      <div className="flex flex-col gap-1.5">
        <Label htmlFor="mcp-name">Name</Label>
        <Input
          id="mcp-name"
          value={name}
          onChange={(e) => setName(e.target.value)}
          placeholder={kind === "http" ? "linear" : "filesystem"}
          pattern="[A-Za-z0-9_\-]{1,32}"
          title="Letters, digits, _ and - only"
          required
          autoFocus
        />
        <p className="text-xs text-muted-foreground">Its tools are named mcp__name__tool.</p>
      </div>
      {kind === "http" ? (
        <RemoteFields url={url} onUrl={setUrl} headers={headers} onHeaders={setHeaders} />
      ) : (
        <>
          <div className="flex flex-col gap-1.5">
            <Label htmlFor="mcp-command">Command</Label>
            <Input
              id="mcp-command"
              className="font-mono"
              value={command}
              onChange={(e) => setCommand(e.target.value)}
              placeholder="npx"
              required
            />
          </div>
          <div className="flex flex-col gap-1.5">
            <Label htmlFor="mcp-args">Arguments, one per line</Label>
            <Textarea
              id="mcp-args"
              className="min-h-20 font-mono text-sm"
              value={args}
              onChange={(e) => setArgs(e.target.value)}
              placeholder={"-y\n@modelcontextprotocol/server-filesystem\n."}
            />
          </div>
          <div className="flex flex-col gap-1.5">
            <Label htmlFor="mcp-env">Environment, KEY=value per line</Label>
            <Textarea
              id="mcp-env"
              className="min-h-16 font-mono text-sm"
              value={env}
              onChange={(e) => setEnv(e.target.value)}
              placeholder="GITHUB_TOKEN=…"
              aria-describedby="mcp-env-note"
            />
            {sandboxed ? (
              <p className="flex gap-1.5 text-xs text-pretty text-muted-foreground" id="mcp-env-note">
                <TriangleAlert className="mt-px size-3.5 shrink-0" strokeWidth={1.75} />
                <span>
                  Encrypted in the database and visible only to you. The server reads them inside the session&apos;s
                  computer, where the agent&apos;s <code className="font-mono">bash</code> can read them too, so use keys
                  that allow only what you&apos;d let the agent do.
                </span>
              </p>
            ) : (
              <p className="text-xs text-muted-foreground" id="mcp-env-note">
                Encrypted in the database and visible only to you. The server gets these plus PATH and HOME.
              </p>
            )}
          </div>
        </>
      )}
      {shown && (
        <p role="alert" className="text-sm text-pretty text-destructive">
          {shown}
        </p>
      )}
      <DialogFooter>
        <Button type="submit" disabled={pending}>
          {server ? "Save" : "Add server"}
        </Button>
      </DialogFooter>
    </form>
  );
}

// Two side-by-side choices: run a command, or connect to a URL. A radio group, so arrow keys move between them.
function KindPicker({ kind, onChange }: { kind: Kind; onChange: (kind: Kind) => void }) {
  const options: { value: Kind; label: string; hint: string; Icon: typeof Globe }[] = [
    { value: "stdio", label: "Run a command", hint: "npx, uvx or a program", Icon: SquareTerminal },
    { value: "http", label: "Connect to a URL", hint: "A remote MCP server", Icon: Globe },
  ];
  return (
    <div role="radiogroup" aria-label="How to reach the server" className="grid grid-cols-2">
      {options.map(({ value, label, hint, Icon }, index) => {
        const selected = kind === value;
        return (
          <button
            key={value}
            type="button"
            role="radio"
            aria-checked={selected}
            tabIndex={selected ? 0 : -1}
            onClick={() => onChange(value)}
            onKeyDown={(e) => {
              if (["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(e.key)) {
                e.preventDefault();
                const next = options[(index + 1) % options.length].value;
                onChange(next);
                // Focus follows the choice, as in a native radio group.
                (e.currentTarget.parentElement?.querySelector(`[data-kind="${next}"]`) as HTMLElement)?.focus();
              }
            }}
            data-kind={value}
            className={cn(
              "flex items-start gap-2 border p-2.5 text-left transition-colors duration-150 outline-none",
              "focus-visible:outline-2 focus-visible:-outline-offset-1 focus-visible:outline-ring",
              index > 0 && "-ml-px",
              selected ? "border-input bg-accent shadow-[inset_2px_0_0_var(--primary)]" : "hover:bg-accent/60",
            )}
          >
            <Icon className="mt-px size-4 shrink-0" strokeWidth={1.75} />
            <span className="flex flex-col">
              <span className="text-[12.5px] font-semibold">{label}</span>
              <span className="text-xs text-muted-foreground">{hint}</span>
            </span>
          </button>
        );
      })}
    </div>
  );
}

// The URL and the headers sent with every request; saved header values are never shown, only replaced.
function RemoteFields({
  url,
  onUrl,
  headers,
  onHeaders,
}: {
  url: string;
  onUrl: (url: string) => void;
  headers: HeaderRow[];
  onHeaders: (rows: HeaderRow[]) => void;
}) {
  function change(key: number, patch: Partial<HeaderRow>) {
    onHeaders(headers.map((row) => (row.key === key ? { ...row, ...patch } : row)));
  }
  const nextKey = Math.max(-1, ...headers.map((row) => row.key)) + 1;

  return (
    <>
      <div className="flex flex-col gap-1.5">
        <Label htmlFor="mcp-url">URL</Label>
        <Input
          id="mcp-url"
          type="url"
          className="font-mono"
          value={url}
          onChange={(e) => onUrl(e.target.value)}
          placeholder="https://mcp.example.com/mcp"
          pattern="https://.+"
          title="An https:// address"
          required
        />
        <p className="text-xs text-pretty text-muted-foreground">
          The server&apos;s streamable HTTP address, usually ending in /mcp. Only public https addresses work.
        </p>
      </div>
      <fieldset className="flex flex-col gap-1.5">
        <legend className="mb-1.5 text-sm font-medium">Headers</legend>
        {headers.length === 0 && (
          <p className="text-xs text-muted-foreground">No headers. Add one if the server needs a token.</p>
        )}
        {headers.map((row) => (
          <div key={row.key} className="flex gap-2">
            <Input
              aria-label="Header name"
              className="w-2/5 font-mono"
              value={row.name}
              onChange={(e) => change(row.key, { name: e.target.value })}
              placeholder="Authorization"
            />
            <Input
              aria-label={`Value of ${row.name || "this header"}`}
              type="password"
              autoComplete="off"
              className="flex-1 font-mono"
              value={row.value}
              onChange={(e) => change(row.key, { value: e.target.value })}
              placeholder={row.saved ? "Saved: leave blank to keep" : "Bearer …"}
            />
            <Button
              type="button"
              variant="ghost"
              size="icon"
              aria-label={`Remove ${row.name || "this header"}`}
              onClick={() => onHeaders(headers.filter((other) => other.key !== row.key))}
            >
              <X />
            </Button>
          </div>
        ))}
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="self-start"
          // The first header is nearly always the bearer token, so its name is filled in.
          onClick={() =>
            onHeaders([
              ...headers,
              { key: nextKey, name: headers.length ? "" : "Authorization", value: "", saved: false },
            ])
          }
        >
          <Plus data-icon="inline-start" />
          Add header
        </Button>
        <p className="flex gap-1.5 text-xs text-pretty text-muted-foreground">
          <ShieldCheck className="mt-px size-3.5 shrink-0" strokeWidth={1.75} />
          <span>
            Encrypted, and never shown again once saved. Only our server sends them, so the agent and its{" "}
            <code className="font-mono">bash</code> can&apos;t read them.
          </span>
        </p>
      </fieldset>
    </>
  );
}
