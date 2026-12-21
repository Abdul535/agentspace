import { FileText, TriangleAlert } from "lucide-react";

import type { ContextFileNote } from "@/lib/api/client";

// Joins names the way a sentence lists them: "A", "A and B".
function listed(paths: string[]): string {
  return paths.length < 2 ? (paths[0] ?? "") : `${paths.slice(0, -1).join(", ")} and ${paths.at(-1)}`;
}

// Says which of the workspace's AGENTS.md / CLAUDE.md the running agent follows, and any it cut or skipped (ADR-041).
export function ContextFilesNote({ files }: { files: ContextFileNote[] }) {
  if (files.length === 0) return null;
  const followed = files.filter((f) => f.status !== "skipped").map((f) => f.path);
  const problems = files.filter((f) => f.status !== "loaded");
  return (
    <div role="status" className="mb-3 flex flex-col gap-1 text-sm text-pretty text-muted-foreground">
      {followed.length > 0 && (
        <p className="flex items-center gap-2">
          <FileText className="size-4 shrink-0" />
          Following {listed(followed)} on this chat&apos;s computer.
        </p>
      )}
      {/* A cut or skipped file changes what the agent does, so it says why instead of failing quietly. */}
      {problems.map((f) => (
        <p key={f.path} className="flex items-center gap-2">
          <TriangleAlert className="size-4 shrink-0" />
          {f.status === "cut" ? `${f.path} is long: ${f.reason}.` : `Skipped ${f.path}: ${f.reason}.`}
        </p>
      ))}
    </div>
  );
}
