"use client";

import { code } from "@streamdown/code";
import { ArrowLeft, CircleAlert, Download, FileX, LoaderCircle } from "lucide-react";
import { Streamdown } from "streamdown";

import { BusyCue } from "@/components/busy-cue";
import { Preview, sizeLabel } from "@/components/chat/output-card";
import { AwayState, ErrorRetry, FileIcon, extensionOf } from "@/components/files/workspace-states";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { FileContent } from "@/lib/api/content";
import {
  FileGoneError,
  FileTooBigError,
  type LoadedFile,
  MAX_DOWNLOAD_BYTES,
  MAX_TEXT_BYTES,
  WorkspaceAwayError,
  useDownloadFile,
  useFileContent,
} from "@/lib/api/files";
import { waitingOn } from "@/lib/api/transfers";

const plugins = { code };
// Highlighting is slow on big files; past this the text shows plain, which is still all of it.
const MAX_HIGHLIGHT_BYTES = 200 * 1024;
// Extensions whose highlighter language has another name.
const LANGUAGES: Record<string, string> = {
  py: "python", rb: "ruby", rs: "rust", sh: "bash", zsh: "bash", yml: "yaml", md: "markdown", mjs: "javascript",
  cjs: "javascript", js: "javascript", ts: "typescript", kt: "kotlin", h: "c", hpp: "cpp", cs: "csharp",
};

// The highlighter's name for a file's language, from its extension; "text" when unknown.
function languageOf(name: string): string {
  const ext = extensionOf(name);
  return LANGUAGES[ext] ?? (ext || "text");
}

// A fenced block that can't be closed early by backticks inside the file.
function fenced(text: string, language: string): string {
  const longest = Math.max(2, ...[...text.matchAll(/`+/g)].map((m) => m[0].length));
  const fence = "`".repeat(longest + 1);
  return `${fence}${language}\n${text}\n${fence}`;
}

/** Download for the file in view, with why it can't when it is over the download cap. */
function DownloadButton({
  download,
  path,
  size,
}: {
  download: ReturnType<typeof useDownloadFile>;
  path: string;
  size: number | null;
}) {
  const blocked =
    size !== null && size > MAX_DOWNLOAD_BYTES
      ? `Too big to download here (${sizeLabel(size)}; the limit is ${sizeLabel(MAX_DOWNLOAD_BYTES)}).`
      : null;
  return (
    <Tooltip>
      {/* A span keeps the tooltip working: a disabled button gets no hover events. */}
      <TooltipTrigger asChild>
        <span tabIndex={blocked ? 0 : undefined}>
          <Button
            variant="ghost"
            size="icon-sm"
            aria-label={`Download ${path}`}
            disabled={blocked !== null || download.isPending}
            onClick={() => download.mutate(path)}
          >
            {download.isPending ? <LoaderCircle className="animate-spin" /> : <Download />}
          </Button>
        </span>
      </TooltipTrigger>
      <TooltipContent side="bottom">
        {blocked ??
          (download.isPending
            ? download.failureReason
              ? "Waiting for the server…"
              : "Downloading…"
            : download.isError && download.variables === path
              ? "Download again"
              : "Download")}
      </TooltipContent>
    </Tooltip>
  );
}

/** Why the last download of this file failed, or that it waits out a busy server (ADR-086), in a strip under the
 * header; it clears when the next try starts. */
function DownloadError({ download, path }: { download: ReturnType<typeof useDownloadFile>; path: string }) {
  // Only this file's: the viewer may stay mounted while another file is opened in it.
  if (download.variables !== path) return null;
  const waiting = waitingOn(download.isPending, download.failureReason);
  if (waiting) return <BusyCue busy={waiting} className="border-b px-3 py-1.5" />;
  if (!download.isError) return null;
  return (
    <p role="alert" className="flex items-start gap-1.5 border-b px-3 py-1.5 text-xs text-pretty text-destructive">
      <CircleAlert className="mt-px size-3.5 shrink-0" strokeWidth={1.75} aria-hidden />
      Couldn&apos;t download it: {download.error.message}
    </p>
  );
}

/** One workspace file, opened from the tree: a header with Back and Download, then the file or why not. */
export function FileViewer({ sessionId, path, onBack }: { sessionId: string; path: string; onBack: () => void }) {
  const query = useFileContent(sessionId, path);
  // Held here, not in the button, so its error can show as a full-width strip right under the button's row.
  const download = useDownloadFile(sessionId);
  const name = path.split("/").pop() ?? path;
  const tooBig = query.error instanceof FileTooBigError ? query.error : null;
  const size = query.data?.size ?? tooBig?.size ?? null;

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="flex h-10 shrink-0 items-center gap-1 border-b px-2">
        <Button variant="ghost" size="icon-sm" aria-label="Back to all files" onClick={onBack}>
          <ArrowLeft />
        </Button>
        <FileIcon name={name} className="size-4 shrink-0 text-muted-foreground" />
        <span className="min-w-0 flex-1 truncate font-mono text-xs" title={path}>
          {path}
        </span>
        {size !== null && (
          <span className="shrink-0 font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase tabular-nums">
            {sizeLabel(size)}
          </span>
        )}
        {/* Refreshes after a run's write show a spinner here rather than blanking the file. */}
        {query.isFetching && !query.isPending && (
          <LoaderCircle className="size-3.5 shrink-0 animate-spin text-muted-foreground" aria-label="Updating" />
        )}
        <DownloadButton download={download} path={path} size={size} />
      </div>
      <DownloadError download={download} path={path} />
      <div className="min-h-0 flex-1 overflow-auto">
        <Body sessionId={sessionId} name={name} query={query} />
      </div>
    </div>
  );
}

// The file itself, or the designed state that says why it can't show.
function Body({ sessionId, name, query }: { sessionId: string; name: string; query: ReturnType<typeof useFileContent> }) {
  // Asking again after a busy refusal (ADR-086): said under the placeholder, or in place of the last error.
  const waiting = waitingOn(query.isFetching, query.failureReason);
  if (query.isPending) {
    return (
      <div className="flex flex-col gap-2 p-3" aria-busy="true" aria-label={`Loading ${name}`}>
        <Skeleton className="h-4 w-3/4" />
        <Skeleton className="h-4 w-1/2" />
        <Skeleton className="h-4 w-2/3" />
        {waiting && <BusyCue busy={waiting} className="pt-1" />}
      </div>
    );
  }
  const error = query.error;
  if (error instanceof WorkspaceAwayError) return <AwayState sessionId={sessionId} away={error} />;
  if (error instanceof FileGoneError) {
    return (
      <p className="flex items-center gap-2 px-3 py-6 text-xs text-pretty text-muted-foreground">
        <FileX className="size-4 shrink-0" strokeWidth={1.75} aria-hidden />
        This file is gone. The agent may have moved or deleted it; go back to see what is there now.
      </p>
    );
  }
  if (error instanceof FileTooBigError) {
    return <Note>Too big to preview ({sizeLabel(error.size)}). Download it to open it.</Note>;
  }
  if (waiting && query.isError) return <BusyCue busy={waiting} className="px-3 py-4" />;
  if (query.isError) {
    return (
      <ErrorRetry
        className="py-4"
        message={`Couldn't open the file: ${query.error.message}`}
        retrying={query.isFetching}
        onRetry={() => query.refetch()}
      />
    );
  }
  return <Contents name={name} file={query.data} />;
}

function Note({ children }: { children: React.ReactNode }) {
  return <p className="px-3 py-6 text-xs text-pretty text-muted-foreground">{children}</p>;
}

/** The file itself: images, PDF, CSV and Markdown as the chat's output cards show them; other text as code. */
function Contents({ name, file }: { name: string; file: LoadedFile }) {
  if (file.size === 0) return <Note>This file is empty.</Note>;
  if (file.preview === "none") return <Note>No preview for this kind of file. Download it to open it.</Note>;
  // The output card's renderers, fed this file (ADR-056): the same safe handling of untrusted bytes.
  const asOutput: FileContent = { type: "file", id: name, name, mime_type: file.mimeType, size: file.size, preview: file.preview };
  if (file.preview === "image" || file.preview === "svg" || file.preview === "pdf") {
    return (
      <div className="flex justify-center bg-muted/40 p-2">
        <Preview file={asOutput} output={file} full={false} />
      </div>
    );
  }
  if (file.text === null) {
    return <Note>Too big to show here ({sizeLabel(file.size)}; up to {sizeLabel(MAX_TEXT_BYTES)} of text shows). Download it to read it.</Note>;
  }
  if (file.mimeType === "text/csv" || file.mimeType === "text/markdown") {
    return <Preview file={asOutput} output={file} full={false} />;
  }
  if (file.size > MAX_HIGHLIGHT_BYTES) {
    return (
      <>
        <p className="border-b px-3 py-1.5 text-xs text-muted-foreground">Large file: shown without highlighting.</p>
        <pre className="px-3 py-2 font-mono text-xs whitespace-pre">{file.text}</pre>
      </>
    );
  }
  // HTML is shown as its source, not run: a workspace file is the model's, never a page on our origin.
  return (
    // Flatten Streamdown's chat code card: the viewer's bar already names the file, so no header, border or padding.
    <div className="text-xs [&_[data-streamdown=code-block-header]]:hidden [&_[data-streamdown=code-block]]:my-0 [&_[data-streamdown=code-block]]:rounded-none [&_[data-streamdown=code-block]]:border-0 [&_[data-streamdown=code-block]]:bg-transparent [&_[data-streamdown=code-block]]:p-0 [&_[data-streamdown=code-block]>div]:rounded-none [&_[data-streamdown=code-block]>div]:border-0 [&_[data-streamdown=code-block]>div]:px-3 [&_[data-streamdown=code-block]>div]:py-2 [&_[data-streamdown=code-block]>div]:text-xs [&_pre]:m-0">
      <Streamdown plugins={plugins} mode="static" controls={false}>
        {fenced(file.text, languageOf(name))}
      </Streamdown>
    </div>
  );
}
