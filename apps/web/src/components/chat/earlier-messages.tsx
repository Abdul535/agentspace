"use client";

import { LoaderCircle, RotateCw } from "lucide-react";

import { LoadError } from "@/components/load-error";
import { Button } from "@/components/ui/button";
import { statusMessage } from "@/lib/api/client";
import { TRANSCRIPT_PAGE_SIZE, type useTranscript } from "@/lib/api/transcript";
import { useLoadMore } from "@/lib/use-load-more";

/** A chat's transcript query, loaded a page at a time (ADR-077). */
type Transcript = ReturnType<typeof useTranscript>;

// Why the last older page failed; the query keeps it while it says so.
function pageError(transcript: Transcript): Error {
  return transcript.error ?? new Error(statusMessage(500));
}

/**
 * The top of the chat (ADR-077). While older messages remain, a row that loads them as it comes within reach of the
 * screen, the same height either way so the messages below never jump; "Couldn't load" with Retry after a page failed,
 * which isn't tried again by itself; and the chat's start marked once it's reached, in a chat long enough to scroll.
 */
export function TranscriptTop({ transcript }: { transcript: Transcript }) {
  const loadEarlier = useLoadMore(transcript, "top");
  if (transcript.isFetchNextPageError) {
    return (
      <LoadError
        what="earlier messages"
        error={pageError(transcript)}
        onRetry={() => void transcript.fetchNextPage()}
        retrying={transcript.isFetchingNextPage}
        className="mb-6"
      />
    );
  }
  if (transcript.hasNextPage) {
    return (
      <div ref={loadEarlier} className="mb-6 flex h-9 items-center justify-center gap-2 text-sm text-muted-foreground">
        <LoaderCircle className="size-3.5 animate-spin" strokeWidth={1.5} aria-hidden />
        Loading earlier messages…
      </div>
    );
  }
  // A chat that fits on a page or two has nothing above to wonder about.
  if ((transcript.data?.length ?? 0) < TRANSCRIPT_PAGE_SIZE) return null;
  return (
    <p className="mb-6 flex h-9 items-center justify-center font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
      Start of this chat
    </p>
  );
}

/**
 * Atop a side panel that reads the loaded messages, while older ones aren't loaded: how much of the chat it covers,
 * and a way to load more (which the chat shows too). Nothing once every message is loaded.
 */
export function LoadedPart({ transcript, total }: { transcript: Transcript; total: number }) {
  if (!transcript.hasNextPage && !transcript.isFetchNextPageError) return null;
  const loaded = transcript.data?.length ?? 0;
  return (
    <div className="flex shrink-0 flex-wrap items-center justify-between gap-x-3 gap-y-1 border-b px-4 py-2 text-xs text-muted-foreground">
      <span className="min-w-0 text-pretty tabular-nums">
        {transcript.isFetchNextPageError
          ? `Couldn't load earlier messages: ${pageError(transcript).message}`
          : `From the newest ${loaded.toLocaleString("en-US")} of ${total.toLocaleString("en-US")} messages.`}
      </span>
      {transcript.isFetchingNextPage ? (
        <span role="status" className="flex items-center gap-1.5">
          <LoaderCircle className="size-3.5 animate-spin" strokeWidth={1.5} aria-hidden />
          Loading…
        </span>
      ) : (
        <Button size="xs" variant="outline" onClick={() => void transcript.fetchNextPage()}>
          {transcript.isFetchNextPageError && <RotateCw data-icon="inline-start" />}
          {transcript.isFetchNextPageError ? "Retry" : "Load earlier"}
        </Button>
      )}
    </div>
  );
}
