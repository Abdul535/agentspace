"use client";

import { Check, KeyRound } from "lucide-react";
import Link from "next/link";

import { Button } from "@/components/ui/button";
import type { ProviderKey } from "@/lib/api/client";
import { useProviderKeys } from "@/lib/api/queries";
import { DOCK_ENTER } from "@/lib/motion";
import { cn } from "@/lib/utils";

// What each key a first chat depends on is for, said before the user meets an error about it.
const WHY: Partial<Record<ProviderKey["purpose"], string>> = {
  model: "Pays for the agent's replies. Chats can't start without it.",
  sandbox: "Gives each chat its own computer, to run commands and keep files.",
};

// The keys a new user still has to add for chats to work, on the home page; gone once every one is saved.
export function SetupChecklist() {
  const keys = useProviderKeys();
  const rows = (keys.data ?? []).filter((k) => WHY[k.purpose] !== undefined);
  // Nothing to set up, or the list didn't load: a chat that needs a key says so itself, with a link.
  if (rows.every((k) => k.last4 !== null)) return null;

  return (
    <section aria-labelledby="setup-title" className={cn("w-full max-w-md border bg-card text-left text-sm", DOCK_ENTER)}>
      <h2 id="setup-title" className="bg-muted px-3 py-1.5 font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
        Finish setting up
      </h2>
      <ul className="divide-y">
        {rows.map((key) => (
          <li key={key.provider} className="flex items-center gap-3 px-3 py-2.5">
            {key.last4 !== null ? (
              <Check aria-label="Added" className="size-4 shrink-0 text-success" strokeWidth={1.75} />
            ) : (
              <KeyRound aria-label="Not added yet" className="size-4 shrink-0 text-muted-foreground" strokeWidth={1.75} />
            )}
            <span className="flex min-w-0 flex-1 flex-col">
              <span className="font-semibold">{key.label} API key</span>
              <span className="text-xs text-pretty text-muted-foreground">{WHY[key.purpose]}</span>
            </span>
            {key.last4 !== null ? (
              <span className="shrink-0 font-mono text-[10.5px] tracking-[0.06em] text-success uppercase">Added</span>
            ) : (
              // Outline: the page's one yellow button is New chat (DESIGN.md).
              <Button size="sm" variant="outline" className="shrink-0" asChild>
                <Link href="/keys">Add key</Link>
              </Button>
            )}
          </li>
        ))}
      </ul>
    </section>
  );
}
