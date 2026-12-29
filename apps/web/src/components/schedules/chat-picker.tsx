"use client";

import { ChevronsUpDown, GitBranch, LoaderCircle, Users } from "lucide-react";
import { useState } from "react";

import { LoadError } from "@/components/load-error";
import { Command, CommandGroup, CommandInput, CommandItem, CommandList } from "@/components/ui/command";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import type { SessionListItem } from "@/lib/api/client";
import { CHAT_SEARCH_MAX_LENGTH, UNTITLED_CHAT, useSessionList } from "@/lib/api/queries";
import { useDebounced } from "@/lib/use-debounced";
import { useLoadMore } from "@/lib/use-load-more";
import { cn } from "@/lib/utils";

// Picks one of the user's chats: a button naming the picked one that opens a search over all of them, loaded a page
// at a time as the list scrolls, like the sidebar's (ADR-076). `className` dresses the button like the form's fields.
export function ChatPicker({
  id,
  value,
  onChange,
  className,
}: {
  id?: string;
  value: SessionListItem | null;
  onChange: (chat: SessionListItem) => void;
  className?: string;
}) {
  const [open, setOpen] = useState(false);
  const title = value && (value.title ?? UNTITLED_CHAT);
  return (
    // Modal: inside a dialog, whose scroll lock would otherwise swallow the wheel over the list.
    <Popover open={open} onOpenChange={setOpen} modal>
      <PopoverTrigger asChild>
        <button type="button" id={id} className={cn("flex items-center justify-between gap-2 text-left", className)}>
          <span className={cn("min-w-0 truncate", !title && "text-muted-foreground")}>{title ?? "Pick a chat"}</span>
          <ChevronsUpDown className="size-3.5 shrink-0 text-muted-foreground" strokeWidth={1.5} />
        </button>
      </PopoverTrigger>
      <PopoverContent align="start" className="w-(--radix-popover-trigger-width) p-0">
        <ChatOptions
          picked={value?.id}
          onPick={(chat) => {
            onChange(chat);
            setOpen(false);
          }}
        />
      </PopoverContent>
    </Popover>
  );
}

// The picker's search and the chats it finds. Mounted only while the picker is open, so a closed one loads nothing;
// with no search it shows the sidebar's list, already loaded.
function ChatOptions({ picked, onPick }: { picked?: string; onPick: (chat: SessionListItem) => void }) {
  const [draft, setDraft] = useState("");
  const search = useDebounced(draft.trim(), 250);
  const chats = useSessionList(search);
  const loadMore = useLoadMore(chats);
  // The chats shown are the last search's until this one's arrive: dimmed meanwhile.
  const searching = draft.trim() !== search || chats.isPlaceholderData;
  // The chats shown may be a search's: an empty list then means no match, not no chats.
  const filtered = searching || search !== "";

  return (
    <Command shouldFilter={false} defaultValue={picked}>
      <CommandInput
        value={draft}
        onValueChange={setDraft}
        maxLength={CHAT_SEARCH_MAX_LENGTH}
        placeholder="Search chats…"
        aria-label="Search chats"
      />
      <CommandList
        aria-busy={searching || chats.isFetchingNextPage}
        className={cn("transition-opacity duration-150", searching && "opacity-60")}
      >
        {chats.isPending && (
          <p className="flex items-center justify-center gap-2 py-6 text-sm text-muted-foreground">
            <LoaderCircle className="size-3.5 animate-spin" strokeWidth={1.5} />
            Loading your chats…
          </p>
        )}
        {chats.isError && !chats.data && (
          <LoadError
            what="your chats"
            error={chats.error}
            onRetry={() => void chats.refetch()}
            retrying={chats.isFetching}
            className="m-1"
          />
        )}
        {chats.data?.length === 0 && (
          <p className="py-6 text-center text-sm text-muted-foreground">
            {filtered ? "No chat matches." : "No chats yet."}
          </p>
        )}
        {chats.data && chats.data.length > 0 && (
          <CommandGroup>
            {chats.data.map((chat) => (
              <CommandItem
                key={chat.id}
                value={chat.id}
                data-checked={chat.id === picked}
                // The API refuses a group (ADR-110), so it says why here instead of after the form is sent.
                disabled={chat.kind === "group"}
                onSelect={() => onPick(chat)}
              >
                {chat.kind === "group" && <Users aria-label="Group" strokeWidth={1.5} />}
                {chat.branched_at != null && <GitBranch aria-label="Branch" strokeWidth={1.5} />}
                <span className="min-w-0 flex-1 truncate">{chat.title ?? UNTITLED_CHAT}</span>
                {chat.kind === "group" && <span className="shrink-0 text-xs">Groups can&apos;t be scheduled yet</span>}
              </CommandItem>
            ))}
          </CommandGroup>
        )}
        {/* Older chats load as the list's end scrolls into reach. */}
        {chats.hasNextPage && !chats.isFetchNextPageError && (
          <div ref={loadMore} className="flex h-8 items-center gap-2 px-3 text-sm text-muted-foreground">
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
            className="m-1"
          />
        )}
      </CommandList>
    </Command>
  );
}
