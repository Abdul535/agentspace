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
  Users,
} from "lucide-react";
import Link from "next/link";
import { useParams, usePathname, useRouter } from "next/navigation";
import { useId, useState } from "react";

import { NewGroupButton } from "@/components/groups/new-group-dialog";
import { LoadError } from "@/components/load-error";
import { Logo } from "@/components/logo";
import { NewSessionButton } from "@/components/new-session-button";
import { SwapIcon } from "@/components/swap-icon";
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
import type { SessionListItem } from "@/lib/api/client";
import {
  CHAT_PAGE_SIZE,
  CHAT_SEARCH_MAX_LENGTH,
  UNTITLED_CHAT,
  useArchiveSession,
  useSessionList,
  useSessionStatus,
} from "@/lib/api/queries";
import { useDebounced } from "@/lib/use-debounced";
import { useLoadMore } from "@/lib/use-load-more";
import { cn } from "@/lib/utils";

// The app's left column: new session, the searchable session list, and links to the settings pages.
export function SessionSidebar() {
  const { id: activeId } = useParams<{ id?: string }>();
  const pathname = usePathname();
  const onSkills = pathname.startsWith("/skills");
  const [draft, setDraft] = useState("");
  const search = useDebounced(draft.trim(), 250);
  const chats = useSessionList(search);
  const status = useSessionStatus();
  const loadMore = useLoadMore(chats);
  // Until the typed search's chats arrive, the list shows the last search's: the search box spins meanwhile.
  const searching = draft.trim() !== search || chats.isPlaceholderData;
  // The chats shown may be a search's: an empty list then means no match, not no chats. Clearing a search that found
  // none would otherwise say "No chats yet." until the whole list is back.
  const filtered = searching || search !== "";
  const running = new Set(status.data?.running);
  const waiting = new Set(status.data?.awaiting_approval);

  return (
    <aside className="flex w-64 shrink-0 flex-col gap-3 border-r bg-sidebar p-3">
      <div className="flex items-center justify-between">
        <Link href="/" className="flex items-center gap-2 px-2 text-sm font-semibold tracking-tight">
          <Logo />
          agentspace
        </Link>
        <ThemeToggle />
      </div>
      <div className="flex gap-2">
        <NewSessionButton className="min-w-0 flex-1" />
        <NewGroupButton className="min-w-0 flex-1" />
      </div>
      <div className="relative">
        <span className="pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-muted-foreground">
          <SwapIcon shown={!searching}>
            <Search className="size-3.5" strokeWidth={1.5} />
          </SwapIcon>
          <SwapIcon shown={searching}>
            <LoaderCircle className="size-3.5 animate-spin" strokeWidth={1.5} />
          </SwapIcon>
        </span>
        <Input
          type="search"
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          maxLength={CHAT_SEARCH_MAX_LENGTH}
          placeholder="Search chats"
          aria-label="Search chats"
          className="pl-8"
        />
      </div>
      <nav
        aria-label="Chats"
        aria-busy={searching || chats.isFetchingNextPage}
        className="-mx-1 flex min-h-0 flex-1 flex-col gap-0.5 overflow-y-auto px-1"
      >
        {chats.isPending && (
          <div className="flex flex-col gap-0.5" aria-label="Loading your chats">
            {Array.from({ length: 4 }, (_, i) => (
              <Skeleton key={i} className="h-9 w-full" />
            ))}
          </div>
        )}
        {chats.isError && !chats.data && (
          <LoadError
            what="your chats"
            error={chats.error}
            onRetry={() => void chats.refetch()}
            retrying={chats.isFetching}
          />
        )}
        {chats.data?.length === 0 && (
          <p className="px-2 text-sm text-muted-foreground">{filtered ? "No chat matches." : "No chats yet."}</p>
        )}
        {chats.data?.map((chat) => (
          <div key={chat.id} className="group relative">
            <Link
              href={`/sessions/${chat.id}`}
              aria-current={chat.id === activeId ? "page" : undefined}
              className={cn(
                "flex items-center gap-2 rounded-md py-2 pr-8 pl-2 text-sm text-muted-foreground transition-colors hover:bg-accent hover:text-foreground",
                "aria-[current=page]:bg-accent aria-[current=page]:text-foreground aria-[current=page]:shadow-[inset_2px_0_0_var(--primary)]",
              )}
            >
              {/* A branch (ADR-054): its header names the chat it came from and links back. */}
              {chat.branched_at != null && (
                <GitBranch aria-label="Branch" className="size-3.5 shrink-0" strokeWidth={1.5} />
              )}
              {chat.kind === "group" && <Users aria-label="Group" className="size-3.5 shrink-0" strokeWidth={1.5} />}
              <span className="min-w-0 flex-1 truncate">{chat.title ?? UNTITLED_CHAT}</span>
              {waiting.has(chat.id) ? (
                // The run waits on the user (ADR-039): a hand, not a spinner, since nothing moves until they answer.
                <Hand
                  aria-label="Waiting for your approval"
                  className="size-3.5 shrink-0 text-link group-hover:hidden group-focus-within:hidden"
                  strokeWidth={1.5}
                />
              ) : running.has(chat.id) && (
                <LoaderCircle
                  aria-label="Running"
                  className="size-3.5 shrink-0 animate-spin group-hover:hidden group-focus-within:hidden"
                  strokeWidth={1.5}
                />
              )}
            </Link>
            {/* A sibling of the link, not inside it: a button can't sit in an <a>. */}
            <ArchiveButton chat={chat} current={chat.id === activeId} running={running.has(chat.id)} />
          </div>
        ))}
        {/* The list's end: older chats load as it scrolls into reach, a row the height of a chat's so none jumps. */}
        {chats.hasNextPage && !chats.isFetchNextPageError && (
          <div ref={loadMore} className="flex h-9 shrink-0 items-center gap-2 px-2 text-sm text-muted-foreground">
            <LoaderCircle className="size-3.5 animate-spin" strokeWidth={1.5} />
            Loading more chats…
          </div>
        )}
        {chats.isFetchNextPageError && (
          <LoadError
            what="more chats"
            error={chats.error}
            onRetry={() => void chats.fetchNextPage()}
            retrying={chats.isFetchingNextPage}
          />
        )}
        {/* Said only under a list long enough to scroll through, where the end isn't plain to see. */}
        {chats.data && !chats.hasNextPage && chats.data.length >= CHAT_PAGE_SIZE && (
          <p className="flex h-9 shrink-0 items-center px-2 font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
            {filtered ? "No more matches" : "No older chats"}
          </p>
        )}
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
function ArchiveButton({ chat, current, running }: { chat: SessionListItem; current: boolean; running: boolean }) {
  const router = useRouter();
  // One mutation per row, so archiving one chat leaves the other rows' buttons alone.
  const archive = useArchiveSession();
  const [confirming, setConfirming] = useState(false);
  const reasonId = useId();
  const title = chat.title ?? UNTITLED_CHAT;
  const blocked = running ? "Stop the agent first, then archive this chat" : null;

  // Awaited, not a `mutate` callback: the chat leaves the list (and this button with it) before the mutation ends,
  // and a callback of an unmounted button never runs, so the open chat's page would stay.
  async function archiveIt() {
    try {
      await archive.mutateAsync(chat.id);
    } catch {
      return; // The popover says why, from `archive.error`.
    }
    setConfirming(false);
    // Archiving the open chat leaves its page, which no longer has a place in the list.
    if (current) router.push("/");
  }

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
            onClick={() => void archiveIt()}
          >
            {archive.isPending ? <LoaderCircle className="animate-spin" /> : <Archive />}
            {archive.isPending ? "Archiving…" : "Archive"}
          </Button>
        </div>
      </PopoverContent>
    </Popover>
  );
}
