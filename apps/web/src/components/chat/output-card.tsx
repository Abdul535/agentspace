"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  Download,
  File,
  FileImage,
  FileSpreadsheet,
  FileText,
  FileX,
  Globe,
  LoaderCircle,
  Maximize2,
  RotateCw,
} from "lucide-react";
import { Streamdown } from "streamdown";

import { BusyCue } from "@/components/busy-cue";
import { imageOutline } from "@/components/chat/image-thumbnails";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogTitle, DialogTrigger } from "@/components/ui/dialog";
import { Skeleton } from "@/components/ui/skeleton";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { FileContent } from "@/lib/api/content";
import {
  fetchOutput,
  type LoadedOutput,
  MAX_TEXT_PREVIEW_BYTES,
  OutputGoneError,
  useOutput,
} from "@/lib/api/outputs";
import { waitingOn } from "@/lib/api/transfers";
import { cn } from "@/lib/utils";

// Rows of a CSV preview; the rest is in the download.
const CSV_ROWS = 50;

// A byte count the way people read it.
export function sizeLabel(size: number): string {
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${Math.round(size / 1024)} KB`;
  return `${(size / 1024 / 1024).toFixed(1)} MB`;
}

// The short type label in the card's header: the extension-like part of the MIME type.
function typeLabel(file: FileContent): string {
  const names: Record<string, string> = {
    "image/svg+xml": "SVG",
    "application/pdf": "PDF",
    "text/markdown": "Markdown",
    "text/plain": "Text",
    "application/json": "JSON",
    "application/octet-stream": "File",
  };
  return names[file.mime_type] ?? file.mime_type.split("/")[1]?.toUpperCase() ?? "File";
}

// Whether this output has a preview the card can show at all (ADR-056 §4).
function previewable(file: FileContent): boolean {
  if (file.preview === "none") return false;
  return !((file.preview === "text" || file.preview === "html") && file.size > MAX_TEXT_PREVIEW_BYTES);
}

// The icon for an output's kind: image, spreadsheet, web page, plain file or text.
function FileIcon({ file, className }: { file: FileContent; className?: string }) {
  const Icon =
    file.preview === "image" || file.preview === "svg"
      ? FileImage
      : file.mime_type === "text/csv"
        ? FileSpreadsheet
        : file.preview === "html"
          ? Globe
          : file.preview === "none"
            ? File
            : FileText;
  return <Icon className={className} strokeWidth={1.75} />;
}

// Hands the browser a file to save, through the cached object URL.
function saveFile(output: LoadedOutput, name: string) {
  const link = document.createElement("a");
  link.href = output.url;
  link.download = name;
  link.click();
}

// The first rows split on commas: a preview, not a parser (quoted commas split too); the download is exact.
function csvRows(text: string): string[][] {
  return text
    .split(/\r?\n/)
    .filter((line) => line.length > 0)
    .slice(0, CSV_ROWS + 1)
    .map((line) => line.split(","));
}

/** The file itself, at card size or full size. Every renderer here is safe for untrusted bytes. */
export function Preview({ file, output, full }: { file: FileContent; output: LoadedOutput; full: boolean }) {
  const frame = full ? "h-[85vh] w-[min(90vw,64rem)]" : "h-72 w-full";
  switch (file.preview) {
    case "image":
    case "svg":
      // An SVG in <img> is a picture: its scripts and links never run (ADR-056 §5).
      return (
        // eslint-disable-next-line @next/next/no-img-element -- blob: URLs; next/image can't optimize them.
        <img
          src={output.url}
          alt={file.name}
          className={cn(
            "object-contain",
            // An SVG is vector, so full size fills the dialog; a raster image never grows past its pixels.
            full ? (file.preview === "svg" ? "max-h-[85vh] w-[min(88vw,64rem)]" : "max-h-[85vh] w-auto") : "max-h-72 w-auto max-w-full",
            file.preview === "svg" && "bg-white",
            imageOutline,
          )}
        />
      );
    case "pdf":
      return <iframe src={output.url} title={file.name} className={cn(frame, "border-0 bg-muted")} />;
    case "html":
      // No `allow-*` at all: no script, no forms, an opaque origin that can't reach ours.
      return <iframe sandbox="" srcDoc={output.text ?? ""} title={file.name} className={cn(frame, "border-0 bg-white")} />;
    case "text":
      return <TextPreview file={file} text={output.text ?? ""} full={full} />;
    default:
      return null;
  }
}

// A text output as a CSV table, rendered Markdown, or plain monospace text.
function TextPreview({ file, text, full }: { file: FileContent; text: string; full: boolean }) {
  const box = full ? "max-h-[85vh] w-[min(90vw,64rem)]" : "max-h-72";
  if (file.mime_type === "text/csv") {
    const [head, ...rows] = csvRows(text);
    return (
      <div className={cn("overflow-auto", box)}>
        <table className="w-full border-collapse font-mono text-xs tabular-nums">
          <thead className="sticky top-0 bg-muted">
            <tr>{head?.map((cell, i) => <th key={i} className="border px-2 py-1 text-left font-semibold text-muted-foreground">{cell}</th>)}</tr>
          </thead>
          <tbody>
            {rows.slice(0, CSV_ROWS).map((row, r) => (
              <tr key={r}>{row.map((cell, i) => <td key={i} className="border px-2 py-1">{cell}</td>)}</tr>
            ))}
          </tbody>
        </table>
      </div>
    );
  }
  if (file.mime_type === "text/markdown") {
    return <div className={cn("overflow-auto px-3 py-2 text-sm", box)}><Streamdown>{text}</Streamdown></div>;
  }
  return <pre className={cn("overflow-auto px-3 py-2 font-mono text-xs whitespace-pre-wrap", box)}>{text}</pre>;
}

/** What the card body says instead of a preview: loading, gone, failed, too big or download-only. */
function Body({ file, query }: { file: FileContent; query: ReturnType<typeof useOutput> }) {
  if (!previewable(file)) {
    const reason =
      file.preview === "none"
        ? "No preview for this kind of file. Download it to open it."
        : `Too big to preview (over ${sizeLabel(MAX_TEXT_PREVIEW_BYTES)}). Download it to read it.`;
    return <p className="px-3 py-2 text-xs text-pretty text-muted-foreground">{reason}</p>;
  }
  // Asking again after a busy refusal (ADR-086): said under the placeholder, or in place of the last error.
  const waiting = waitingOn(query.isFetching, query.failureReason);
  if (query.isPending) {
    return (
      <div className="flex flex-col gap-2 p-3" aria-busy="true" aria-label={`Loading ${file.name}`}>
        <Skeleton className={file.preview === "text" ? "h-20 w-full" : "h-48 w-full"} />
        {waiting && <BusyCue busy={waiting} />}
      </div>
    );
  }
  if (query.error instanceof OutputGoneError) {
    return (
      <p className="flex items-center gap-2 px-3 py-3 text-xs text-muted-foreground">
        <FileX className="size-4 shrink-0" strokeWidth={1.75} />
        This file no longer exists. The chat it was shown in may have been deleted.
      </p>
    );
  }
  if (waiting && query.isError) return <BusyCue busy={waiting} className="px-3 py-3" />;
  if (query.isError) {
    return (
      <div className="flex items-center gap-3 px-3 py-3 text-xs">
        <span className="text-destructive">Couldn&apos;t load the preview: {query.error.message}</span>
        <Button variant="outline" size="xs" onClick={() => query.refetch()} disabled={query.isFetching}>
          {query.isFetching ? <LoaderCircle className="animate-spin" /> : <RotateCw />}
          Retry
        </Button>
      </div>
    );
  }
  return (
    <div className="flex justify-center bg-muted/40 p-2">
      <Preview file={file} output={query.data} full={false} />
    </div>
  );
}

/** A file the model showed (ADR-056): a preview where it is safe, its name, type and size, Open and Download. */
export function OutputCard({ file }: { file: FileContent }) {
  const queryClient = useQueryClient();
  const canPreview = previewable(file);
  const query = useOutput(file, canPreview);
  const gone = query.error instanceof OutputGoneError;
  const download = useMutation({
    mutationFn: () => fetchOutput(queryClient, file),
    onSuccess: (output) => saveFile(output, file.name),
  });
  const downloadError = download.error instanceof OutputGoneError ? null : download.error;
  // A download waiting out a busy server; for a previewed file the body already says so.
  const downloadWaiting = canPreview ? null : waitingOn(download.isPending, query.failureReason);
  const blocked = gone || download.error instanceof OutputGoneError ? "This file no longer exists" : null;

  return (
    <div id={`output-${file.id}`} className="scroll-mt-4 border bg-card text-sm" data-testid="output-card">
      <div className="flex min-h-9 items-center gap-2 border-b bg-muted px-3 py-1">
        <FileIcon file={file} className="size-4 shrink-0 text-muted-foreground" />
        <span className="truncate font-mono text-xs font-semibold">{file.name}</span>
        <span className="shrink-0 font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase tabular-nums">
          {typeLabel(file)} · {sizeLabel(file.size)}
        </span>
        <span className="ml-auto flex shrink-0 items-center gap-1">
          {canPreview && query.isSuccess && (
            <Dialog>
              <Tooltip>
                <TooltipTrigger asChild>
                  <DialogTrigger asChild>
                    <Button variant="ghost" size="icon-sm" aria-label={`Open ${file.name} full size`}>
                      <Maximize2 />
                    </Button>
                  </DialogTrigger>
                </TooltipTrigger>
                <TooltipContent side="bottom">Open full size</TooltipContent>
              </Tooltip>
              <DialogContent className="w-auto gap-2 p-2 sm:max-w-[min(92vw,66rem)]">
                <DialogTitle className="pr-8 font-mono text-xs">{file.name}</DialogTitle>
                <div className="flex justify-center">
                  <Preview file={file} output={query.data} full />
                </div>
              </DialogContent>
            </Dialog>
          )}
          <Tooltip>
            {/* A span keeps the tooltip working: a disabled button gets no hover events. */}
            <TooltipTrigger asChild>
              <span tabIndex={blocked ? 0 : undefined}>
                <Button
                  variant="ghost"
                  size="icon-sm"
                  aria-label={`Download ${file.name}`}
                  disabled={blocked !== null || download.isPending}
                  onClick={() => download.mutate()}
                >
                  {download.isPending ? <LoaderCircle className="animate-spin" /> : <Download />}
                </Button>
              </span>
            </TooltipTrigger>
            <TooltipContent side="bottom">{blocked ?? `Download ${file.name}`}</TooltipContent>
          </Tooltip>
        </span>
      </div>
      <Body file={file} query={query} />
      {downloadWaiting && <BusyCue busy={downloadWaiting} className="border-t px-3 py-1.5" />}
      {downloadError && (
        <p role="alert" className="border-t px-3 py-1.5 text-xs text-pretty text-destructive">
          Couldn&apos;t download it: {downloadError.message}
        </p>
      )}
      {!canPreview && download.error instanceof OutputGoneError && (
        <p className="border-t px-3 py-1.5 text-xs text-muted-foreground">This file no longer exists.</p>
      )}
    </div>
  );
}

/** Every file a tool result showed, one card each. */
export function OutputCards({ files, className }: { files: FileContent[]; className?: string }) {
  if (files.length === 0) return null;
  return (
    <div className={cn("flex flex-col gap-2", className)}>
      {files.map((file) => (
        <OutputCard key={file.id} file={file} />
      ))}
    </div>
  );
}
