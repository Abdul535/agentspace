"use client";

import { Plus } from "lucide-react";
import Link from "next/link";

import { Button } from "@/components/ui/button";

// "New chat": opens the home page's message box; nothing is made until its first message is sent (ADR-097).
export function NewSessionButton({ className }: { className?: string }) {
  return (
    <Button asChild className={className}>
      <Link href="/">
        <Plus data-icon="inline-start" />
        New chat
      </Link>
    </Button>
  );
}
