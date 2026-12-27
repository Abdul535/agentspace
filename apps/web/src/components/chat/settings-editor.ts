"use client";

import { type SessionChange, useUpdateSession } from "@/lib/api/queries";

/**
 * How a picker on the message box changes the chat's settings: a chat PATCHes them (`useSessionSettings`), a chat not
 * made yet keeps them until its first message (ADR-097). Shaped like the mutation, so a picker reads the same either way.
 */
export type SettingsEditor = {
  /** A change is on its way; the picker shows it with a spinner. */
  pending: boolean;
  /** The last change asked for, kept after it settles so an error can say what failed. */
  variables: SessionChange | undefined;
  /** Why the last change failed; null when it didn't. */
  error: string | null;
  /** Makes `change`; `onDone` runs once it took, e.g. to close the menu. */
  apply: (change: SessionChange, onDone?: () => void) => void;
};

// A chat's settings, saved on the server; one per picker, so each shows only its own change on its way.
export function useSessionSettings(sessionId: string): SettingsEditor {
  const update = useUpdateSession(sessionId);
  return {
    pending: update.isPending,
    variables: update.variables,
    error: update.isError ? update.error.message : null,
    apply: (change, onDone) => update.mutate(change, { onSuccess: onDone }),
  };
}
