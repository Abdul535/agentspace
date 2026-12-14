"use client";

import { CircleCheck, CircleX, Globe, KeyRound, Loader2, Pencil, Plug, Plus, ShieldX, Trash2 } from "lucide-react";
import { useState, useSyncExternalStore } from "react";

import { McpServerForm } from "@/components/mcp/mcp-server-form";
import { SignInPanel, SignInResultBanner } from "@/components/mcp/mcp-sign-in";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import { Switch } from "@/components/ui/switch";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { McpServer, McpServerCreate, McpServerTest, McpServerUpdate } from "@/lib/api/client";
import { getMcpAdminToken, setMcpAdminToken, subscribeMcpAdminToken } from "@/lib/api/mcp-admin-token";
import {
  useCreateMcpServer,
  useDeleteMcpServer,
  useMcpServers,
  useTestMcpServer,
  useUpdateMcpServer,
} from "@/lib/api/queries";

// The MCP settings page: the saved servers, a switch per server, and add, edit, test and delete (ADR-017).
export function McpServers() {
  const servers = useMcpServers();
  const create = useCreateMcpServer();
  const update = useUpdateMcpServer();
  // `undefined` = dialog closed, `null` = adding, a server = editing it.
  const [editing, setEditing] = useState<McpServer | null>();

  const saving = editing ? update : create;
  // In a sandbox backend, servers start in the user's own sandbox: no admin token, MCP always on (ADR-036).
  const sandboxed = servers.data?.runs_in_sandbox ?? false;

  const done = { onSuccess: () => setEditing(undefined) };
  const createServer = (body: McpServerCreate) => create.mutate(body, done);
  const updateServer = (change: McpServerUpdate) => editing && update.mutate({ id: editing.id, change }, done);

  function openForm(server: McpServer | null) {
    create.reset();
    update.reset();
    setEditing(server);
  }

  return (
    <div className="mx-auto flex w-full max-w-2xl flex-col gap-6 p-6">
      <header className="flex items-start justify-between gap-4">
        <div className="flex flex-col gap-1">
          <h1 className="text-xl font-semibold tracking-tight text-balance">MCP servers</h1>
          <p className="text-sm text-pretty text-muted-foreground">
            {sandboxed
              ? "Programs that give the agent more tools: a command that starts inside a session's own computer, next to its files, or a remote server our server connects to by URL. Each enabled one joins your sessions on their next message."
              : "Programs that give the agent more tools: a command the API starts, or a remote server it connects to by URL. Each enabled one joins your sessions on their next message."}
          </p>
        </div>
        <Button onClick={() => openForm(null)}>
          <Plus data-icon="inline-start" />
          Add server
        </Button>
      </header>

      <SignInResultBanner servers={servers.data?.servers} />

      {servers.data && !servers.data.mcp_enabled && (
        <Alert>
          <AlertTitle>MCP is off</AlertTitle>
          <AlertDescription className="text-pretty">
            Starting a server runs its command on this machine, so the API starts or connects to none until you set{" "}
            <code className="font-mono">AGENTSPACE_ENABLE_MCP=true</code> in <code className="font-mono">apps/api/.env</code>{" "}
            and restart it. You can still add servers now.
          </AlertDescription>
        </Alert>
      )}

      {servers.data && !sandboxed && !servers.data.admin_token_set && (
        <Alert>
          <AlertTitle>No admin token</AlertTitle>
          <AlertDescription className="text-pretty">
            Adding, changing or testing a server needs a secret only you know. Set{" "}
            <code className="font-mono">AGENTSPACE_MCP_ADMIN_TOKEN</code> in <code className="font-mono">apps/api/.env</code>,
            restart the API, then enter it below.
          </AlertDescription>
        </Alert>
      )}
      {servers.data?.admin_token_set && !sandboxed && <AdminTokenField />}

      {servers.isPending && <Skeleton className="h-24 w-full" />}
      {servers.isError && <p className="text-sm text-destructive">Can&apos;t load MCP servers.</p>}
      {servers.data?.servers.length === 0 && (
        <div className="flex flex-col items-center gap-2 rounded-xl border border-dashed p-10 text-center">
          <Plug className="text-muted-foreground" />
          <p className="text-sm text-muted-foreground">No servers yet.</p>
          <p className="text-xs text-pretty text-muted-foreground">
            Add one with a command such as <code className="font-mono">npx</code>, or connect to a remote server&apos;s URL.
          </p>
        </div>
      )}
      <ul className="flex flex-col gap-3">
        {servers.data?.servers.map((server) => (
          <ServerCard
            key={server.id}
            server={server}
            canTest={servers.data.mcp_enabled}
            sandboxed={sandboxed}
            onEdit={() => openForm(server)}
          />
        ))}
      </ul>

      <McpServerForm
        open={editing !== undefined}
        onOpenChange={(open) => !open && setEditing(undefined)}
        server={editing ?? undefined}
        pending={saving.isPending}
        error={saving.error?.message}
        sandboxed={sandboxed}
        onCreate={createServer}
        onUpdate={updateServer}
      />
    </div>
  );
}

// One server: its command line or URL, an on/off switch, and its test result once tested.
function ServerCard({
  server,
  canTest,
  sandboxed,
  onEdit,
}: {
  server: McpServer;
  canTest: boolean;
  sandboxed: boolean;
  onEdit: () => void;
}) {
  const update = useUpdateMcpServer();
  const remove = useDeleteMcpServer();
  const test = useTestMcpServer();
  const remote = server.transport === "http";
  const envCount = Object.keys(server.env).length;
  const headerCount = server.header_names.length;
  // A server that wants OAuth (ADR-047): saved on its row, or just found by a test before the list refetched.
  const signIn = server.sign_in ?? (test.data?.needs_sign_in ? { status: "needs_sign_in" as const, error: null } : null);
  // Why Test can't be pressed right now, shown on hover and focus; undefined when it can.
  const testBlocked = !canTest
    ? "MCP is off: set AGENTSPACE_ENABLE_MCP=true in the API to start servers."
    : test.isPending
      ? "A test is already running."
      : undefined;

  return (
    <li className="flex flex-col gap-3 rounded-xl border bg-card p-4">
      <div className="flex items-start justify-between gap-3">
        <div className="flex min-w-0 flex-col gap-1">
          <span className="font-mono text-sm font-medium">{server.name}</span>
          <code className="flex min-w-0 items-center gap-1 font-mono text-xs text-muted-foreground" title={where(server)}>
            {remote && <Globe className="size-3.5 shrink-0" strokeWidth={1.75} aria-label="Remote server" />}
            <span className="truncate">{where(server)}</span>
          </code>
          {remote && headerCount > 0 && (
            <span className="text-xs text-muted-foreground">
              <span className="tabular-nums">{headerCount}</span> header{headerCount === 1 ? "" : "s"}:{" "}
              <span className="font-mono">{server.header_names.join(", ")}</span>
            </span>
          )}
          {envCount > 0 && (
            <span className="text-xs text-muted-foreground tabular-nums">
              {envCount} environment variable{envCount === 1 ? "" : "s"}
            </span>
          )}
        </div>
        <Switch
          checked={server.enabled}
          disabled={update.isPending}
          onCheckedChange={(enabled) => update.mutate({ id: server.id, change: { enabled } })}
          aria-label={server.enabled ? `Disable ${server.name}` : `Enable ${server.name}`}
        />
      </div>
      <div className="flex gap-2">
        <Tooltip>
          {/* A span keeps the tooltip working: a disabled button gets no hover events. */}
          <TooltipTrigger asChild>
            <span tabIndex={testBlocked ? 0 : undefined}>
              <Button
                variant="outline"
                size="sm"
                disabled={Boolean(testBlocked)}
                aria-describedby={testBlocked ? `test-blocked-${server.id}` : undefined}
                onClick={() => test.mutate(server.id)}
              >
                {test.isPending ? (
                  <Loader2 className="animate-spin" data-icon="inline-start" />
                ) : (
                  <Plug data-icon="inline-start" />
                )}
                Test
              </Button>
            </span>
          </TooltipTrigger>
          <TooltipContent side="top" id={testBlocked ? `test-blocked-${server.id}` : undefined}>
            {testBlocked ??
              (remote
                ? "Connect to it from our server and list its tools"
                : sandboxed
                  ? "Start it once in your test computer and list its tools"
                  : "Start it once and list its tools")}
          </TooltipContent>
        </Tooltip>
        <Button variant="ghost" size="sm" onClick={onEdit}>
          <Pencil data-icon="inline-start" />
          Edit
        </Button>
        <Button
          variant="ghost"
          size="sm"
          className="ml-auto text-muted-foreground hover:text-destructive"
          disabled={remove.isPending}
          onClick={() => window.confirm(`Delete ${server.name}?`) && remove.mutate(server.id)}
        >
          <Trash2 data-icon="inline-start" />
          Delete
        </Button>
      </div>
      {remote && signIn && <SignInPanel server={server} signIn={signIn} />}
      {test.isPending && (remote ? <TestConnecting /> : <TestStarting sandboxed={sandboxed} />)}
      {!test.isPending && test.error && (
        <p className="text-sm text-pretty text-destructive">Couldn&apos;t run the test: {test.error.message}</p>
      )}
      {!test.isPending && test.data && <TestResult result={test.data} remote={remote} />}
    </li>
  );
}

// While a test runs: in a sandbox, the first one also creates (or wakes) the user's test computer.
function TestStarting({ sandboxed }: { sandboxed: boolean }) {
  return (
    <div role="status" aria-live="polite" className="flex flex-col gap-1 border bg-muted/50 p-3">
      <span className="flex items-center gap-1.5 text-sm font-medium">
        <Loader2 className="size-4 animate-spin text-muted-foreground" strokeWidth={1.75} />
        {sandboxed ? "Starting a test computer…" : "Starting the server…"}
      </span>
      <span className="text-xs text-pretty text-muted-foreground">
        {sandboxed
          ? "The server runs in a computer of your own, kept for tests. Creating or waking it can take a minute; then the server starts and lists its tools."
          : "Starting it and listing its tools. A first `npx` or `uvx` start downloads the server, which can take a while."}
      </span>
    </div>
  );
}

// While a remote server is tested: our server connects to it, no computer to start.
function TestConnecting() {
  return (
    <div role="status" aria-live="polite" className="flex flex-col gap-1 border bg-muted/50 p-3">
      <span className="flex items-center gap-1.5 text-sm font-medium">
        <Loader2 className="size-4 animate-spin text-muted-foreground" strokeWidth={1.75} />
        Connecting…
      </span>
      <span className="text-xs text-pretty text-muted-foreground">
        Our server is connecting to the URL and listing its tools. This takes a few seconds; it gives up after 30.
      </span>
    </div>
  );
}

// The API's failure text, split into what went wrong and the server's own last output (its stderr).
function splitError(error: string): { message: string; output?: string } {
  const at = error.indexOf("Its last output:\n");
  if (at === -1) return { message: error };
  return { message: error.slice(0, at).trim(), output: error.slice(at + "Its last output:\n".length) };
}

// What a test found: the tools the server offers, or why it failed to start or connect.
function TestResult({ result, remote }: { result: McpServerTest; remote: boolean }) {
  // The sign-in panel above already says what's needed and has the button.
  if (result.needs_sign_in) return null;
  if (result.blocked) {
    return (
      <div role="alert" className="flex flex-col gap-2 border border-destructive/40 bg-destructive/5 p-3">
        <span className="flex items-center gap-1.5 text-sm font-medium text-destructive">
          <ShieldX className="size-4" strokeWidth={1.75} /> Blocked: private address
        </span>
        <p className="text-sm text-pretty">{result.error}</p>
        <p className="text-xs text-pretty text-muted-foreground">
          Addresses such as localhost, 10.x, 192.168.x and the cloud metadata address are always refused. Use the
          server&apos;s public https URL instead.
        </p>
      </div>
    );
  }
  if (!result.ok) {
    const { message, output } = splitError(result.error ?? "No reason given.");
    return (
      <div role="alert" className="flex flex-col gap-2 border border-destructive/40 bg-destructive/5 p-3">
        <span className="flex items-center gap-1.5 text-sm font-medium text-destructive">
          <CircleX className="size-4" strokeWidth={1.75} /> {remote ? "Couldn't connect" : "Failed to start"}
        </span>
        <p className="text-sm text-pretty">{message}</p>
        {output && (
          <div className="flex flex-col gap-1">
            <span className="font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
              Last output
            </span>
            <pre className="max-h-48 overflow-auto border bg-card p-2 font-mono text-xs whitespace-pre-wrap">
              {output}
            </pre>
          </div>
        )}
        <p className="text-xs text-pretty text-muted-foreground">
          {/* The API words a failure of the computer itself (not the server) as "The sandbox …". */}
          {remote
            ? "Fix the URL or headers with Edit, then test again."
            : message.startsWith("The sandbox")
              ? "The test computer itself had a problem, not your server. Test again in a moment."
              : "Fix the command, arguments or environment with Edit, then test again."}
        </p>
      </div>
    );
  }
  return (
    <div className="flex flex-col gap-2 rounded-lg bg-muted/50 p-3">
      <span className="flex items-center gap-1.5 text-sm font-medium">
        <CircleCheck className="size-4 text-success" />
        Connected{result.server_name && ` to ${result.server_name}`}
        {result.server_version && <span className="text-muted-foreground"> {result.server_version}</span>}
        <span className="text-muted-foreground tabular-nums">
          · {result.tools?.length ?? 0} tool{result.tools?.length === 1 ? "" : "s"}
        </span>
      </span>
      <ul className="flex max-h-64 flex-col gap-1.5 overflow-auto">
        {result.tools?.map((tool) => (
          <li key={tool.name} className="text-xs">
            <span className="font-mono font-medium">{tool.name}</span>
            {tool.description && (
              <span className="line-clamp-2 text-pretty text-muted-foreground">{tool.description}</span>
            )}
          </li>
        ))}
      </ul>
    </div>
  );
}

// Where the server is: its URL, or its command as one line (display only; the API never uses a shell).
function where(server: McpServer): string {
  if (server.transport === "http") return server.url ?? "";
  return [server.command, ...server.args].join(" ");
}

// Where the user enters the API's MCP admin token; it is kept in this browser and sent with every change.
function AdminTokenField() {
  // Read on the client only: the server render has no storage, so it starts as "" there.
  const saved = useSyncExternalStore(subscribeMcpAdminToken, getMcpAdminToken, () => "");
  const [draft, setDraft] = useState("");

  function save(event: React.FormEvent) {
    event.preventDefault();
    setMcpAdminToken(draft.trim());
    setDraft("");
  }

  return (
    <form onSubmit={save} className="flex flex-col gap-1.5">
      <Label htmlFor="mcp-admin-token" className="flex items-center gap-1.5">
        <KeyRound className="size-4" strokeWidth={1.5} />
        Admin token
      </Label>
      <div className="flex gap-2">
        <Input
          id="mcp-admin-token"
          type="password"
          autoComplete="off"
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          placeholder={saved ? "Saved in this browser" : "The value of AGENTSPACE_MCP_ADMIN_TOKEN"}
        />
        <Button type="submit" variant="outline" disabled={!draft.trim()}>
          Save
        </Button>
        {saved && (
          <Button type="button" variant="ghost" onClick={() => setMcpAdminToken("")}>
            Forget
          </Button>
        )}
      </div>
      <p className="text-xs text-pretty text-muted-foreground">
        Needed to add, change, delete or test servers, since those run commands on the API&apos;s machine.
      </p>
    </form>
  );
}
