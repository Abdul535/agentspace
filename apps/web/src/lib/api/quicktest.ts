"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { authHeaders } from "@/lib/auth/browser";

import { api, errorMessage } from "./client";
import { rateLimitWait } from "./rate-limit";
import type { components } from "./schema";
import { HttpError, readSse } from "./stream";

type Schemas = components["schemas"];
export type Todo = Schemas["Todo"];
export type StreamedNumber = Schemas["StreamedNumber"];

const todosKey = ["quicktest", "todos"] as const;

// The quicktest todo list, kept in the API's memory.
export function useTodos() {
  return useQuery({
    queryKey: todosKey,
    queryFn: async () => {
      const { data, error } = await api.GET("/quicktest/todos");
      if (error) throw new Error(errorMessage(error));
      return data;
    },
  });
}

// Adds a todo and refreshes the list.
export function useCreateTodo() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (title: string) => {
      const { data, error } = await api.POST("/quicktest/todos", { body: { title } });
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: todosKey }),
  });
}

// Renames a todo or ticks it off, and refreshes the list.
export function useUpdateTodo() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ id, ...body }: { id: string; title?: string; done?: boolean }) => {
      const { data, error } = await api.PATCH("/quicktest/todos/{todo_id}", {
        params: { path: { todo_id: id } },
        body,
      });
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: todosKey }),
  });
}

// Removes a todo and refreshes the list.
export function useDeleteTodo() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (id: string) => {
      const { error } = await api.DELETE("/quicktest/todos/{todo_id}", { params: { path: { todo_id: id } } });
      if (error) throw new Error(errorMessage(error));
    },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: todosKey }),
  });
}

/** What `streamNumbers` yields: a number, or a note that the connection dropped and it is reconnecting. */
export type NumberStreamItem =
  | { type: "number"; number: StreamedNumber }
  | { type: "reconnecting"; attempt: number; maxAttempts: number };

const MAX_RECONNECTS = 5;
const RECONNECT_DELAY_MS = 1000;

/** Start counting up from `number`, `count` values, into a new Redis Stream on the server; returns its id. */
export async function createNumberStream(number: number, count: number, signal: AbortSignal): Promise<string> {
  const { data, error } = await api.POST("/quicktest/streams", { body: { number, count, delay_ms: 300 }, signal });
  if (error) throw new Error(errorMessage(error));
  return data.id;
}

/**
 * Yield a stream's numbers from the first, then live ones as the server writes them, until it ends.
 *
 * The numbers live in a Redis Stream, so following an id again (after a reload, say) replays them all.
 * When the connection drops, this reconnects with the last event id it got, so the numbers continue
 * where they left off. A stream that no longer exists (expired after an hour) throws an `HttpError`.
 */
export async function* followNumbers(streamId: string, signal: AbortSignal): AsyncGenerator<NumberStreamItem> {
  let lastEventId: string | null = null;
  let attempt = 0;
  while (true) {
    try {
      const response = await fetch(`/api/quicktest/streams/${encodeURIComponent(streamId)}/events`, {
        headers: {
          ...(await authHeaders()),
          accept: "text/event-stream",
          ...(lastEventId ? { "last-event-id": lastEventId } : {}),
        },
        signal,
      });
      const events: AsyncGenerator<{ id: string | null; event: StreamedNumber }> = readSse(response);
      for await (const { id, event } of events) {
        lastEventId = id;
        attempt = 0;
        yield { type: "number", number: event };
      }
      return;
    } catch (err) {
      // An error status (say, the stream expired) or a stop by the user won't get better by trying again.
      if (signal.aborted || err instanceof HttpError || attempt >= MAX_RECONNECTS) throw err;
      attempt += 1;
      yield { type: "reconnecting", attempt, maxAttempts: MAX_RECONNECTS };
      // Refused over a rate limit: not before its budget is back (ADR-085).
      const delay = Math.max(RECONNECT_DELAY_MS, rateLimitWait(err) ?? 0);
      await new Promise((resolve) => setTimeout(resolve, delay));
    }
  }
}
