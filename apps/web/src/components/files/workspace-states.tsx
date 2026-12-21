"use client";

import {
  File,
  FileArchive,
  FileCode,
  FileImage,
  FileJson,
  FileSpreadsheet,
  FileText,
  FolderOpen,
  KeyRound,
  LoaderCircle,
  Moon,
  RotateCw,
} from "lucide-react";
import Link from "next/link";

import { Button } from "@/components/ui/button";
import { type WorkspaceAway, useWakeWorkspace } from "@/lib/api/files";
import { cn } from "@/lib/utils";

/** The sandbox sleeps (with Wake it), there are no files yet, or a Daytona key is missing: a designed state, never an error (ADR-058). */
export function AwayState({ sessionId, away }: { sessionId: string; away: Pick<WorkspaceAway, "status" | "message"> }) {
  const wake = useWakeWorkspace(sessionId);
  if (away.status === "empty") {
    return (
      <div className="flex flex-col items-center gap-2 px-6 py-12 text-center">
        <FolderOpen className="size-6 text-muted-foreground" strokeWidth={1.75} aria-hidden />
        <p className="font-medium">No files yet</p>
        <p className="text-xs text-pretty text-muted-foreground">
          Files the agent writes in this chat show up here as it writes them.
        </p>
      </div>
    );
  }
  if (away.status === "no_key") {
    return (
      <div className="flex flex-col items-center gap-2 px-6 py-12 text-center">
        <KeyRound className="size-6 text-muted-foreground" strokeWidth={1.75} aria-hidden />
        <p className="font-medium">Add your Daytona API key</p>
        <p className="text-xs text-pretty text-muted-foreground">{away.message}</p>
        <Button className="mt-2" size="sm" asChild>
          <Link href={`/keys?next=/sessions/${encodeURIComponent(sessionId)}`}>Add key</Link>
        </Button>
      </div>
    );
  }
  return (
    <div className="flex flex-col items-center gap-2 px-6 py-12 text-center" role="status">
      <Moon className="size-6 text-muted-foreground" strokeWidth={1.75} aria-hidden />
      <p className="font-medium">This chat&apos;s computer is asleep</p>
      <p className="text-xs text-pretty text-muted-foreground">
        It sleeps after a while without use, to save cost. Its files are kept. Wake it to look at them; sending a
        message wakes it too.
      </p>
      <Button className="mt-2" size="sm" disabled={wake.isPending} onClick={() => wake.mutate()}>
        {wake.isPending ? <LoaderCircle className="animate-spin" /> : <Moon />}
        {wake.isPending ? "Waking… usually a few seconds" : "Wake it"}
      </Button>
      {wake.isError && (
        <p role="alert" className="text-xs text-pretty text-destructive">
          Couldn&apos;t wake it: {wake.error.message}
        </p>
      )}
    </div>
  );
}

/** A failed load, said plainly, with a Retry that shows it is retrying. */
export function ErrorRetry({
  message,
  retrying,
  onRetry,
  className,
}: {
  message: string;
  retrying: boolean;
  onRetry: () => void;
  className?: string;
}) {
  return (
    <div className={cn("flex items-center gap-3 px-3 py-2 text-xs", className)} role="alert">
      <span className="min-w-0 flex-1 text-pretty text-destructive">{message}</span>
      <Button variant="outline" size="xs" onClick={onRetry} disabled={retrying}>
        {retrying ? <LoaderCircle className="animate-spin" /> : <RotateCw />}
        Retry
      </Button>
    </div>
  );
}

const CODE = new Set([
  "ts", "tsx", "js", "jsx", "mjs", "cjs", "py", "rb", "go", "rs", "java", "kt", "c", "h", "cpp", "hpp", "cs",
  "php", "swift", "sh", "bash", "zsh", "sql", "css", "scss", "html", "vue", "svelte", "toml", "yaml", "yml", "xml",
]);
const IMAGES = new Set(["png", "jpg", "jpeg", "gif", "webp", "svg", "ico", "bmp"]);
const ARCHIVES = new Set(["zip", "tar", "gz", "tgz", "bz2", "xz", "7z", "rar"]);

/** The file's extension, lower-cased; "" when it has none. */
export function extensionOf(name: string): string {
  const dot = name.lastIndexOf(".");
  return dot > 0 ? name.slice(dot + 1).toLowerCase() : "";
}

/** An icon for a file by its name; the viewer decides what the bytes really are. */
export function FileIcon({ name, className }: { name: string; className?: string }) {
  const ext = extensionOf(name);
  const Icon =
    ext === "json"
      ? FileJson
      : ext === "csv" || ext === "tsv" || ext === "xlsx"
        ? FileSpreadsheet
        : IMAGES.has(ext)
          ? FileImage
          : ARCHIVES.has(ext)
            ? FileArchive
            : CODE.has(ext)
              ? FileCode
              : ext === "md" || ext === "txt" || ext === "log" || ext === "pdf"
                ? FileText
                : File;
  return <Icon className={className} strokeWidth={1.75} aria-hidden />;
}
