"use client";

import { useEffect, useState } from "react";

import { scrollParent } from "@/lib/motion";

// How far beyond the visible part of its scroll container a list's end starts loading the next page, so neither a
// scroll nor a Tab to the last row has to wait at the end.
const AHEAD_PX = 160;

/** What `useLoadMore` reads off an infinite query. */
type Pages = {
  hasNextPage: boolean;
  isFetching: boolean;
  isFetchNextPageError: boolean;
  fetchNextPage: (options?: { cancelRefetch?: boolean }) => Promise<unknown>;
};

// A ref for the row at a list's end: when that row comes within reach of its scroll container's visible part, the
// list's next page loads, one at a time. After a page fails, nothing loads until the user presses Retry, so a failing
// API isn't asked again and again. `at` is where the end is: the bottom of a list of chats, the top of a transcript.
export function useLoadMore(
  { hasNextPage, isFetching, isFetchNextPageError, fetchNextPage }: Pages,
  at: "top" | "bottom" = "bottom",
) {
  const [end, setEnd] = useState<HTMLElement | null>(null);
  useEffect(() => {
    if (!end || !hasNextPage || isFetching || isFetchNextPageError) return;
    // Made afresh after each load: a new observer reports at once, so a page too short to push the end out of reach
    // loads the next one. Until then, only the end coming into reach loads anything, never a stale sighting.
    const observer = new IntersectionObserver(
      ([entry]) => {
        if (entry.isIntersecting) void fetchNextPage({ cancelRefetch: false });
      },
      {
        root: scrollParent(end),
        rootMargin: at === "top" ? `${AHEAD_PX}px 0px 0px 0px` : `0px 0px ${AHEAD_PX}px 0px`,
      },
    );
    observer.observe(end);
    return () => observer.disconnect();
  }, [end, hasNextPage, isFetching, isFetchNextPageError, fetchNextPage, at]);
  return setEnd;
}
