import { cn } from "@/lib/utils";

// The agentspace mark: brackets (the space) around a yellow square (the agent). Brackets follow the text color.
export function Logo({ className }: { className?: string }) {
  return (
    <svg viewBox="0 0 32 32" aria-hidden="true" className={cn("size-4 shrink-0", className)}>
      <path d="M11 3H3v26h8M21 3h8v26h-8" fill="none" stroke="currentColor" strokeWidth="3" />
      <rect x="11" y="11" width="10" height="10" className="fill-primary" />
    </svg>
  );
}
