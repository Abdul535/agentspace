import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api, errorMessage } from "@/lib/api/client";
import { pollAfter } from "@/lib/api/rate-limit";
import type { components } from "@/lib/api/schema";

type Schemas = components["schemas"];
export type PreviewApp = Schemas["PreviewApp"];
export type PreviewLink = Schemas["PreviewLinkOut"];
export type PreviewList = Schemas["PreviewList"] | Schemas["PreviewsAsleep"];

/** A link was refused for a reason the pane shows as a state, not an error: nothing listens, or the sandbox sleeps. */
export class PreviewRefusedError extends Error {
  constructor(
    readonly code: "not_listening" | "asleep",
    message: string,
  ) {
    super(message);
  }
}

// How often the list looks again while something may change it: an agent at work, a running task, an open pane.
export const LIVE_POLL_MS = 3000;

export const previewKeys = {
  list: (sessionId: string) => ["previews", sessionId] as const,
};

/** The apps listening in the chat's workspace (ADR-061); polls while `live`, and never wakes a sleeping sandbox. */
export function usePreviews(sessionId: string, live: boolean) {
  return useQuery({
    queryKey: previewKeys.list(sessionId),
    queryFn: async (): Promise<PreviewList> => {
      const { data, error } = await api.GET("/sessions/{session_id}/previews", {
        params: { path: { session_id: sessionId } },
      });
      if (error || !data) throw new Error(errorMessage(error));
      return data;
    },
    // Polling pauses in a hidden tab (TanStack's default), so a forgotten tab lets the sandbox sleep. Refused over a
    // rate limit, it waits for its budget (ADR-085).
    refetchInterval: (query) => (live ? pollAfter(query.state.error, LIVE_POLL_MS) : false),
    staleTime: 0,
    retry: 1,
  });
}

/** A fresh link to one app; refused with `PreviewRefusedError` when the port went quiet or the sandbox sleeps. */
export async function fetchPreviewLink(sessionId: string, port: number): Promise<PreviewLink> {
  const { data, error, response } = await api.POST("/sessions/{session_id}/previews/{port}/link", {
    params: { path: { session_id: sessionId, port } },
  });
  if (response.status === 409 && error && typeof error === "object" && "detail" in error) {
    const detail = (error as { detail: { code?: string; message?: string } }).detail;
    if (detail.code === "not_listening" || detail.code === "asleep") {
      throw new PreviewRefusedError(detail.code, detail.message ?? "");
    }
  }
  if (error || !data) throw new Error(errorMessage(error));
  return data;
}

/** Wakes the chat's sleeping sandbox (the files panel's route, ADR-058), then looks at the list again. */
export function useWakeForPreview(sessionId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async () => {
      const { error } = await api.POST("/sessions/{session_id}/workspace/wake", {
        params: { path: { session_id: sessionId } },
      });
      if (error) throw new Error(errorMessage(error));
    },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: previewKeys.list(sessionId) }),
  });
}
