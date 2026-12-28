"use client";

import { type InfiniteData, type QueryClient, useInfiniteQuery } from "@tanstack/react-query";

import { api, errorMessage, type Message, type UserMessage } from "./client";
import type { components } from "./schema";

// A chat's transcript, a page at a time (ADR-077): the chat opens on its newest messages and loads older ones as the
// reader scrolls up. Messages are only ever added at the end, so a loaded page never goes stale: the newest end is
// brought up to date by `refreshTranscript`, and a live run shows what it adds until then.

/** A saved message and its place in the transcript (`seq`, from 0). */
export type TranscriptEntry = components["schemas"]["TranscriptEntry"];

/** A message as the chat shows it, with its place in the transcript. The prompt just sent isn't `saved` yet: its
 * `seq` is where it will go. */
export type ShownMessage = TranscriptEntry & { saved: boolean };

/** Messages finished during a live run, each with its place when the server said it (null from an older API). */
export type LiveMessage = { seq: number | null; message: Message };

/** What a `run_snapshot` gave: the messages from `start` on that the chat lacked when it attached. */
export type RunBase = { start: number; messages: Message[] };

/** Messages in a page of the transcript; the API allows up to 100. */
export const TRANSCRIPT_PAGE_SIZE = 50;
// Pages read to bring the newest end up to date; further behind than that, the transcript starts over from the newest.
const CATCH_UP_PAGES = 4;

/** A page of the transcript as cached: its messages, oldest first. */
type TranscriptPage = { entries: TranscriptEntry[] };
export type TranscriptPages = InfiniteData<TranscriptPage, number | null>;

/** Query key of a chat's transcript; under a root of its own, so refetching the chat never reloads its pages. */
export const transcriptKey = (sessionId: string) => ["transcript", sessionId] as const;

// Up to a page of the chat's messages before position `before` (the newest when null), oldest first.
async function fetchPage(sessionId: string, before: number | null): Promise<TranscriptPage> {
  const { data, error, response } = await api.GET("/sessions/{session_id}/messages", {
    params: {
      path: { session_id: sessionId },
      query: { limit: TRANSCRIPT_PAGE_SIZE, ...(before !== null ? { before } : {}) },
    },
  });
  // An API from before paging has no such route: its chat carries every message, which make one page.
  if (response.status === 405) return wholeTranscript(sessionId);
  if (error) throw new Error(errorMessage(error));
  return { entries: data.toReversed() };
}

// Every message of the chat, from an API older than ADR-077 that sent them all with the chat.
async function wholeTranscript(sessionId: string): Promise<TranscriptPage> {
  const { data, error } = await api.GET("/sessions/{session_id}", { params: { path: { session_id: sessionId } } });
  if (error) throw new Error(errorMessage(error));
  const messages = (data as { messages?: Message[] }).messages ?? [];
  return { entries: messages.map((message, seq) => ({ seq, message })) };
}

// The loaded pages as one list, oldest first.
function entriesOf(pages: TranscriptPages): TranscriptEntry[] {
  return pages.pages.toReversed().flatMap((page) => page.entries);
}

// The position after the newest loaded message: where the next one goes.
function endOf(pages: TranscriptPages): number {
  const newest = pages.pages[0]?.entries.at(-1);
  return newest ? newest.seq + 1 : 0;
}

// The chat's transcript: its newest page first, then older pages as the chat's top comes into reach (ADR-077).
// Never refetched: loaded pages can't go stale, and `refreshTranscript` adds what is newer.
export function useTranscript(sessionId: string) {
  return useInfiniteQuery({
    queryKey: transcriptKey(sessionId),
    queryFn: ({ pageParam }) => fetchPage(sessionId, pageParam),
    initialPageParam: null as number | null,
    // The page before holds what came before this page's oldest message; there is none once that is the first.
    getNextPageParam: (page) => {
      const oldest = page.entries[0]?.seq;
      return oldest !== undefined && oldest > 0 ? oldest : null;
    },
    select: entriesOf,
    staleTime: Infinity,
  });
}

/**
 * Shows a new chat's first prompt as typed before its transcript loads, so the chat opens on it instead of a skeleton.
 * The copy is marked stale: the chat's page refetches it on open and the saved message, which can differ (stored
 * images, resolved `@` mentions), takes its place. Leaves a transcript that already loaded alone.
 */
export function seedFirstPrompt(queryClient: QueryClient, sessionId: string, prompt: UserMessage) {
  const key = transcriptKey(sessionId);
  if (queryClient.getQueryData(key)) return;
  queryClient.setQueryData<TranscriptPages>(key, { pages: [{ entries: [{ seq: 0, message: prompt }] }], pageParams: [null] });
  void queryClient.invalidateQueries({ queryKey: key, exact: true, refetchType: "none" });
}

/** The position after the newest message of the chat's loaded transcript; null until its first page has loaded. */
export function transcriptEnd(queryClient: QueryClient, sessionId: string): number | null {
  const pages = queryClient.getQueryData<TranscriptPages>(transcriptKey(sessionId));
  return pages ? endOf(pages) : null;
}

// Chats whose transcript a refresh is bringing up to date right now.
const refreshing = new Set<string>();

/**
 * Adds the messages saved since the newest loaded one, e.g. once a run ends; the pages loaded before stay as they are,
 * so nothing the reader scrolled to moves. Further behind than a few pages, the transcript starts over from its newest
 * page instead. Rejects when a page can't be fetched, leaving the transcript as it was.
 */
export async function refreshTranscript(queryClient: QueryClient, sessionId: string): Promise<void> {
  refreshing.add(sessionId);
  try {
    await catchUp(queryClient, sessionId);
  } finally {
    refreshing.delete(sessionId);
  }
}

/**
 * Refreshes the transcript when the chat holds more messages (`length`, from the chat itself) than it has loaded:
 * added by another tab, a schedule or a model switch's notice. Left alone while a refresh is under way already.
 */
export function catchUpTranscript(queryClient: QueryClient, sessionId: string, length: number) {
  const end = transcriptEnd(queryClient, sessionId);
  if (end === null || length <= end || refreshing.has(sessionId)) return;
  // A failure leaves it behind; the chat's next refetch tries again.
  refreshTranscript(queryClient, sessionId).catch(() => {});
}

// Fetches pages from the newest down to the loaded end, and adds what they hold past it.
async function catchUp(queryClient: QueryClient, sessionId: string) {
  const key = transcriptKey(sessionId);
  const end = transcriptEnd(queryClient, sessionId);
  // Not loaded yet: its first page will be newer than anything fetched here.
  if (end === null) return;
  let newest: TranscriptPage | null = null;
  let fresh: TranscriptEntry[] = [];
  let before: number | null = null;
  for (let read = 0; read < CATCH_UP_PAGES; read++) {
    const page = await fetchPage(sessionId, before);
    newest ??= page;
    fresh = [...page.entries.filter((entry) => entry.seq >= end), ...fresh];
    const oldest = page.entries[0]?.seq;
    if (oldest === undefined || oldest <= end) {
      await rewrite(queryClient, key, (pages) => withNewer(pages, fresh));
      return;
    }
    before = oldest;
  }
  // Too far behind (a long run watched from elsewhere): the newest page alone, older ones loading on scroll again.
  const restart = newest;
  if (restart) await rewrite(queryClient, key, () => ({ pages: [restart], pageParams: [null] }));
}

// Rewrites the loaded pages. An older page still loading is stopped first, since it would land on the pages it started
// from and undo the rewrite; the chat's top, still in reach, asks for it again.
async function rewrite(
  queryClient: QueryClient,
  key: ReturnType<typeof transcriptKey>,
  change: (pages: TranscriptPages) => TranscriptPages,
) {
  await queryClient.cancelQueries({ queryKey: key, exact: true });
  queryClient.setQueryData<TranscriptPages>(key, (pages) => pages && change(pages));
}

// The pages with `fresh` added to the newest: only what comes right after it, so two refreshes never add one twice.
function withNewer(pages: TranscriptPages, fresh: TranscriptEntry[]): TranscriptPages {
  const end = endOf(pages);
  const newer = fresh.filter((entry) => entry.seq >= end);
  if (newer.length === 0 || newer[0].seq !== end) return pages;
  const [newest, ...older] = pages.pages;
  return { ...pages, pages: [{ entries: [...newest.entries, ...newer] }, ...older] };
}

/**
 * The transcript as the chat shows it: the loaded messages, then what the live run has that they don't yet (its
 * snapshot, then the messages it finished), then the prompt just sent. A saved message never changes, so where two
 * sources hold the same place, the first one's copy is shown.
 */
export function shownMessages(
  loaded: TranscriptEntry[],
  run: { base: RunBase | null; messages: LiveMessage[]; sent: UserMessage | null },
): ShownMessage[] {
  const shown: ShownMessage[] = loaded.map((entry) => ({ ...entry, saved: true }));
  let end = (loaded.at(-1)?.seq ?? -1) + 1;
  // A message without a place (an older API's live run) goes right after the last one.
  const add = (seq: number | null, message: Message) => {
    const at = seq ?? end;
    if (at < end) return;
    shown.push({ seq: at, message, saved: true });
    end = at + 1;
  };
  const base = run.base;
  if (base) base.messages.forEach((message, index) => add(base.start + index, message));
  for (const live of run.messages) add(live.seq, live.message);
  if (run.sent) shown.push({ seq: end, message: run.sent, saved: false });
  return shown;
}
