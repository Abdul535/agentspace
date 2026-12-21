"use client";

import {
  Archive,
  Bot,
  Brain,
  BookOpen,
  CalendarClock,
  FileText,
  GitBranch,
  Hand,
  KeyRound,
  ListChecks,
  LoaderCircle,
  LayoutGrid,
  Plug,
  Search,
} from "lucide-react";
import Link from "next/link";
import { useParams, usePathname, useRouter } from "next/navigation";
import { useId, useState } from "react";

import { LoadError } from "@/components/load-error";
import { Logo } from "@/components/logo";
import { NewSessionButton } from "@/components/new-session-button";
import { ThemeToggle } from "@/components/theme-toggle";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  Popover,
  PopoverContent,
  PopoverDescription,
  PopoverHeader,
  PopoverTitle,
  PopoverTrigger,
} from "@/components/ui/popover";
import { Skeleton } from "@/components/ui/skeleton";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { UserMenu } from "@/components/user-menu";
import type { Session } from "@/lib/api/client";
import { useArchiveSession, useSessions } from "@/lib/api/queries";
import { cn } from "@/lib/utils";

// The app's left column: new session, the searchable session list, and links to the settings pages.
export function SessionSidebar() {
  const { id: activeId } = useParams<{ id?: string }>();
  const pathname = usePathname();
  const onSkills = pathname.startsWith("/skills");
  const sessions = useSessions();
  const [query, setQuery] = useState("");

  const needle = query.trim().toLowerCase();
  const shown = sessions.data?.filter((s) => (s.title ?? "Untitled chat").toLowerCase().includes(needle));

  return (
    <aside className="flex w-64 shrink-0 flex-col gap-3 border-r bg-sidebar p-3">
      <div className="flex items-center justify-between">
        <Link href="/" className="flex items-center gap-2 px-2 text-sm font-semibold tracking-tight">
          <Logo />
          agentspace
        </Link>
        <ThemeToggle />
      </div>
      <NewSessionButton className="w-full" />
      <div className="relative">
        <Search
          className="pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-muted-foreground"
          strokeWidth={1.5}
        />
        <Input
          type="search"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder="Search chats"
          aria-label="Search chats"
          className="pl-8"
        />
      </div>
      <nav className="-mx-1 flex min-h-0 flex-1 flex-col gap-0.5 overflow-y-auto px-1">
        {sessions.isPending &&
          Array.from({ length: 4 }, (_, i) => <Skeleton key={i} className="h-8 w-full" />)}
        {sessions.isError && (
          <LoadError
            what="your chats"
            error={sessions.error}
            onRetry={() => void sessions.refetch()}
            retrying={sessions.isFetching}
          />
        )}
        {sessions.data?.length === 0 && <p className="px-2 text-sm text-muted-foreground">No chats yet.</p>}
        {sessions.data?.length !== 0 && shown?.length === 0 && (
          <p className="px-2 text-sm text-muted-foreground">No chat matches.</p>
        )}
        {shown?.map((session) => (
          <div key={session.id} className="group relative">
            <Link
              href={`/sessions/${session.id}`}
              aria-current={session.id === activeId ? "page" : undefined}
              className={cn(
                "flex items-center gap-2 rounded-md py-2 pr-8 pl-2 text-sm text-muted-foreground transition-colors hover:bg-accent hover:text-foreground",
                "aria-[current=page]:bg-accent aria-[current=page]:text-foreground aria-[current=page]:shadow-[inset_2px_0_0_var(--primary)]",
              )}
            >
              {/* A branch (ADR-054): its header names the chat it came from and links back. */}
              {session.branched_at != null && (
                <GitBranch aria-label="Branch" className="size-3.5 shrink-0" strokeWidth={1.5} />
              )}
              <span className="min-w-0 flex-1 truncate">{session.title ?? "Untitled chat"}</span>
              {session.awaiting_approval ? (
                // The run waits on the user (ADR-039): a hand, not a spinner, since nothing moves until they answer.
                <Hand
                  aria-label="Waiting for your approval"
                  className="size-3.5 shrink-0 text-link group-hover:hidden group-focus-within:hidden"
                  strokeWidth={1.5}
                />
              ) : session.running && (
                <LoaderCircle
                  aria-label="Running"
                  className="size-3.5 shrink-0 animate-spin group-hover:hidden group-focus-within:hidden"
                  strokeWidth={1.5}
                />
              )}
            </Link>
            {/* A sibling of the link, not inside it: a button can't sit in an <a>. */}
            <ArchiveButton session={session} current={session.id === activeId} />
          </div>
        ))}
      </nav>
      {/* App-wide settings pages, under the session list. */}
      <div className="flex flex-col gap-0.5">
        <Link
          href="/skills"
          aria-current={onSkills ? "page" : undefined}
          className={cn(
            "flex items-center gap-2 rounded-md px-2 py-2 text-sm text-muted-foreground transition-colors hover:bg-accent hover:text-foreground",
            "aria-[current=page]:bg-accent aria-[current=page]:text-foreground aria-[current=page]:shadow-[inset_2px_0_0_var(--primary)]",
          )}
        >
          <BookOpen className="size-4" strokeWidth={1.5} />
          Skills
        </Link>
        <Link
          href="/templates"
          aria-current={pathname === "/templates" ? "page" : undefined}
          className={cn(
            "flex items-center gap-2 rounded-md px-2 py-2 text-sm text-muted-foreground transition-colors hover:bg-accent hover:text-foreground",
            "aria-[current=page]:bg-accent aria-[current=page]:text-foreground aria-[current=page]:shadow-[inset_2px_0_0_var(--primary)]",
          )}
        >
          <FileText className="size-4" strokeWidth={1.5} />
          Templates
        </Link>
        <Link
          href="/agents"
          aria-current={pathname === "/agents" ? "page" : undefined}
          className={cn(
            "flex items-center gap-2 rounded-md px-2 py-2 text-sm text-muted-foreground transition-colors hover:bg-accent hover:text-foreground",
            "aria-[current=page]:bg-accent aria-[current=page]:text-foreground aria-[current=page]:shadow-[inset_2px_0_0_var(--primary)]",
          )}
        >
          <Bot className="size-4" strokeWidth={1.5} />
          Agents
        </Link>
        <Link
          href="/memory"
          aria-current={pathname === "/memory" ? "page" : undefined}
          className={cn(
            "flex items-center gap-2 rounded-md px-2 py-2 text-sm text-muted-foreground transition-colors hover:bg-accent hover:text-foreground",
            "aria-[current=page]:bg-accent aria-[current=page]:text-foreground aria-[current=page]:shadow-[inset_2px_0_0_var(--primary)]",
          )}
        >
          <Brain className="size-4" strokeWidth={1.5} />
          Memory
        </Link>
        <Link
          href="/playbooks"
          aria-current={pathname === "/playbooks" ? "page" : undefined}
          className={cn(
            "flex items-center gap-2 rounded-md px-2 py-2 text-sm text-muted-foreground transition-colors hover:bg-accent hover:text-foreground",
            "aria-[current=page]:bg-accent aria-[current=page]:text-foreground aria-[current=page]:shadow-[inset_2px_0_0_var(--primary)]",
          )}
        >
          <ListChecks className="size-4" strokeWidth={1.5} />
          Playbooks
        </Link>
        <Link
          href="/schedules"
          aria-current={pathname === "/schedules" ? "page" : undefined}
          className={cn(
            "flex items-center gap-2 rounded-md px-2 py-2 text-sm text-muted-foreground transition-colors hover:bg-accent hover:text-foreground",
            "aria-[current=page]:bg-accent aria-[current=page]:text-foreground aria-[current=page]:shadow-[inset_2px_0_0_var(--primary)]",
          )}
        >
          <CalendarClock className="size-4" strokeWidth={1.5} />
          Schedules
        </Link>
        <Link
          href="/apps"
          aria-current={pathname === "/apps" ? "page" : undefined}
          className={cn(
            "flex items-center gap-2 rounded-md px-2 py-2 text-sm text-muted-foreground transition-colors hover:bg-accent hover:text-foreground",
            "aria-[current=page]:bg-accent aria-[current=page]:text-foreground aria-[current=page]:shadow-[inset_2px_0_0_var(--primary)]",
          )}
        >
          <LayoutGrid className="size-4" strokeWidth={1.5} />
          Apps
        </Link>
        <Link
          href="/mcp"
          aria-current={pathname === "/mcp" ? "page" : undefined}
          className={cn(
            "flex items-center gap-2 rounded-md px-2 py-2 text-sm text-muted-foreground transition-colors hover:bg-accent hover:text-foreground",
            "aria-[current=page]:bg-accent aria-[current=page]:text-foreground aria-[current=page]:shadow-[inset_2px_0_0_var(--primary)]",
          )}
        >
          <Plug className="size-4" strokeWidth={1.5} />
          MCP servers
        </Link>
        <Link
          href="/keys"
          aria-current={pathname === "/keys" ? "page" : undefined}
          className={cn(
            "flex items-center gap-2 rounded-md px-2 py-2 text-sm text-muted-foreground transition-colors hover:bg-accent hover:text-foreground",
            "aria-[current=page]:bg-accent aria-[current=page]:text-foreground aria-[current=page]:shadow-[inset_2px_0_0_var(--primary)]",
          )}
        >
          <KeyRound className="size-4" strokeWidth={1.5} />
          API keys
        </Link>
      </div>
      <UserMenu />
    </aside>
  );
}

// A row's archive control, shown on hover or focus. It asks first: an archived chat can't be opened from the app again.
function ArchiveButton({ session, current }: { session: Session; current: boolean }) {
  const router = useRouter();
  // One mutation per row, so archiving one chat leaves the other rows' buttons alone.
  const archive = useArchiveSession();
  const [confirming, setConfirming] = useState(false);
  const reasonId = useId();
  const title = session.title ?? "Untitled chat";
  const blocked = session.running ? "Stop the agent first, then archive this chat" : null;

  return (
    <Popover
      open={confirming}
      onOpenChange={(next) => {
        setConfirming(next);
        // Reopening asks afresh, without the last attempt's error.
        if (!next) archive.reset();
      }}
    >
      <Tooltip>
        {/* A span keeps the tooltip working: a disabled button gets no hover or focus events. */}
        <TooltipTrigger asChild>
          <span
            tabIndex={blocked ? 0 : undefined}
            aria-describedby={blocked ? reasonId : undefined}
            className={cn(
              "absolute top-1/2 right-1 -translate-y-1/2 opacity-0 transition-opacity duration-150",
              "group-hover:opacity-100 group-focus-within:opacity-100",
              confirming && "opacity-100",
            )}
          >
            <PopoverTrigger asChild>
              <button
                type="button"
                disabled={blocked !== null}
                aria-label={`Archive ${title}`}
                className={cn(
                  "flex size-6 items-center justify-center rounded-sm text-muted-foreground transition-colors duration-150",
                  "hover:bg-background hover:text-foreground focus-visible:outline-2 focus-visible:outline-ring",
                  "aria-expanded:bg-background aria-expanded:text-foreground disabled:cursor-not-allowed disabled:opacity-40",
                  "disabled:hover:bg-transparent disabled:hover:text-muted-foreground",
                )}
              >
                <Archive className="size-3.5" strokeWidth={1.5} />
              </button>
            </PopoverTrigger>
          </span>
        </TooltipTrigger>
        <TooltipContent side="right" id={blocked ? reasonId : undefined}>
          {blocked ?? "Archive"}
        </TooltipContent>
      </Tooltip>
      <PopoverContent side="right" align="start" className="w-64">
        <PopoverHeader>
          <PopoverTitle>Archive this chat?</PopoverTitle>
          <PopoverDescription className="text-xs text-pretty break-words">
            &ldquo;{title}&rdquo; leaves the list. Archived chats can&apos;t be opened from the app yet.
          </PopoverDescription>
        </PopoverHeader>
        {archive.isError && (
          <p role="alert" className="text-xs text-pretty text-destructive">
            Couldn&apos;t archive it: {archive.error.message}
          </p>
        )}
        <div className="flex justify-end gap-2">
          <Button size="sm" variant="ghost" onClick={() => setConfirming(false)}>
            Cancel
          </Button>
          <Button
            size="sm"
            variant="destructive"
            disabled={archive.isPending}
            onClick={() =>
              archive.mutate(session.id, {
                // Archiving the open chat leaves its page, which no longer has a place in the list.
                onSuccess: () => {
                  setConfirming(false);
                  if (current) router.push("/");
                },
              })
            }
          >
            {archive.isPending ? <LoaderCircle className="animate-spin" /> : <Archive />}
            {archive.isPending ? "Archiving…" : "Archive"}
          </Button>
        </div>
      </PopoverContent>
    </Popover>
  );
}
