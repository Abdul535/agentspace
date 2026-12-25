"use client";

import { Loader2, Plus } from "lucide-react";
import { useRouter } from "next/navigation";

import { Button } from "@/components/ui/button";
import { useCreateSession } from "@/lib/api/queries";

// "New chat": creates a chat and opens it; the icon spins while that's on its way, so the click visibly landed, and a
// failure says why under the button (its parent lays the two out).
export function NewSessionButton({ className }: { className?: string }) {
  const router = useRouter();
  const create = useCreateSession({ opensEmpty: true });

  return (
    <>
      <Button
        className={className}
        disabled={create.isPending}
        onClick={() => create.mutate(undefined, { onSuccess: (session) => router.push(`/sessions/${session.id}`) })}
      >
        {create.isPending ? <Loader2 data-icon="inline-start" className="animate-spin" /> : <Plus data-icon="inline-start" />}
        New chat
      </Button>
      {create.isError && (
        <p role="alert" className="max-w-sm text-xs text-pretty text-destructive">
          Couldn&apos;t start a chat: {create.error.message}
        </p>
      )}
    </>
  );
}
