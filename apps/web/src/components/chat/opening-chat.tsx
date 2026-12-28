"use client";

import type { ReactNode } from "react";

import { Composer } from "@/components/chat/composer";
import { type Approvals, MessageList } from "@/components/chat/message-list";
import { Skeleton } from "@/components/ui/skeleton";
import type { UserMessage } from "@/lib/api/client";
import { useOpeningPrompt } from "@/lib/api/start-chat";

// A chat's page before the chat itself is in (ADR-103): laid out like `Chat`, so what it shows stays in place when the
// chat replaces it. Shown by the home page while a first message starts its chat, and by the chat's page while it loads.

const NO_TOOLS = new Set<string>();
const NO_OUTPUT = new Map<string, string>();
const NO_DETAILS = new Map();
const NO_APPROVALS: Approvals = { open: null, outcomes: new Map(), answer: async () => {} };
const IGNORE = () => {};

/**
 * The chat's frame: a header whose title is still loading, then `prompt` (the first message, on its way to the agent)
 * or skeleton messages, and the message box at the bottom. With a prompt the box is the real
 * one, read-only with Send spinning, as on the home page; `controls` are its pickers, a skeleton when left out.
 */
export function ChatPlaceholder({ prompt, controls }: { prompt: UserMessage | null; controls?: ReactNode }) {
  return (
    <div className="flex h-full">
      <div className="flex min-w-0 flex-1 flex-col">
        <header className="flex h-12 shrink-0 items-center gap-3 border-b px-6">
          <Skeleton className="mr-auto h-4 w-48" />
        </header>
        <div className="min-h-0 flex-1 overflow-y-auto">
          <div className="mx-auto w-full max-w-3xl px-6 py-8">
            {prompt ? (
              <MessageList
                entries={[{ seq: 0, message: prompt, saved: false }]}
                draft={null}
                draftThinking={null}
                pendingTools={NO_TOOLS}
                toolOutput={NO_OUTPUT}
                toolDetails={NO_DETAILS}
                approvals={NO_APPROVALS}
                // No "Working…" yet: it fades in late, and a swap to the chat would replay that as a blink. Send spins.
                running={false}
                working={false}
              />
            ) : (
              <div className="flex flex-col gap-4">
                <Skeleton className="h-10 w-1/2 self-end" />
                <Skeleton className="h-20 w-full" />
              </div>
            )}
          </div>
        </div>
        <div className="mx-auto w-full max-w-3xl px-6 pb-6">
          {prompt ? (
            <Composer
              value=""
              onChange={IGNORE}
              running={false}
              sending
              canAttach
              queued={[]}
              onSend={IGNORE}
              onQueue={IGNORE}
              onStop={IGNORE}
              images={[]}
              onImagesChange={IGNORE}
              controls={controls ?? <ControlsSkeleton />}
            />
          ) : (
            // Not a real box: what's typed here would be lost when the chat replaces it.
            <div className="flex flex-col gap-2" aria-hidden>
              <Skeleton className="h-[78px] w-full" />
              <div className="-mt-1 -ml-2 flex items-center">
                <ControlsSkeleton />
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}

/** In place of the message box's model and approval pickers while what they show loads; goes in `controls`. */
export function ControlsSkeleton() {
  return <Skeleton className="ml-2 h-7 w-40" />;
}

/** The chat page's loading state: the chat's frame, with the first message of a chat just started from the home page. */
export function ChatPageFallback() {
  return <ChatPlaceholder prompt={useOpeningPrompt()} />;
}
