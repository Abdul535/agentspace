"use client";

import { useMutation } from "@tanstack/react-query";
import { Download, FileCode2, FileText, LoaderCircle } from "lucide-react";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { api, errorMessage, type ExportFormat } from "@/lib/api/client";

// The two file kinds the API renders (ADR-043), with what each one keeps.
const FORMATS: { format: ExportFormat; label: string; hint: string; Icon: typeof FileText }[] = [
  { format: "markdown", label: "Markdown (.md)", hint: "Text only; images become a note", Icon: FileText },
  { format: "html", label: "Web page (.html)", hint: "One file with images; opens in any browser", Icon: FileCode2 },
];

// The filename the API chose, from `Content-Disposition`, or a plain fallback.
function filenameOf(response: Response, format: ExportFormat): string {
  const match = /filename="([^"]+)"/.exec(response.headers.get("content-disposition") ?? "");
  return match?.[1] ?? `session.${format === "markdown" ? "md" : "html"}`;
}

// Hands the browser a file to save, through a temporary object URL.
function saveFile(blob: Blob, filename: string) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.click();
  // Some browsers read the URL after click() returns, so it is freed a moment later.
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

/** The chat header's export button: download the session as Markdown or HTML (ADR-043). */
export function ExportSession({
  sessionId,
  empty,
  running,
  iconOnly = false,
}: {
  sessionId: string;
  empty: boolean;
  running: boolean;
  // Hide the label (not from screen readers) when a side panel leaves the header short of room.
  iconOnly?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const download = useMutation({
    mutationFn: async (format: ExportFormat) => {
      const { data, error, response } = await api.GET("/sessions/{session_id}/export", {
        params: { path: { session_id: sessionId }, query: { format } },
        parseAs: "blob",
      });
      // A proxy or crash answers without our JSON `detail`; then the status code is all there is to say.
      const hasDetail = error !== null && typeof error === "object" && "detail" in error;
      if (!response.ok || !data) throw new Error(hasDetail ? errorMessage(error) : `the server answered ${response.status}`);
      saveFile(data, filenameOf(response, format));
    },
    onSuccess: () => setOpen(false),
  });
  const blocked = empty ? "Nothing to export yet: send a message first" : null;

  return (
    <Popover
      open={open}
      onOpenChange={(next) => {
        setOpen(next);
        // A stale error from an earlier try shouldn't greet the next one.
        if (next) download.reset();
      }}
    >
      <Tooltip>
        {/* A span keeps the tooltip working: a disabled button gets no hover events. */}
        <TooltipTrigger asChild>
          <span tabIndex={blocked ? 0 : undefined} aria-describedby={blocked ? "export-blocked" : undefined}>
            <PopoverTrigger asChild>
              <Button variant="ghost" size="sm" disabled={blocked !== null}>
                <Download />
                <span className={iconOnly ? "sr-only min-[1800px]:not-sr-only" : undefined}>Export</span>
              </Button>
            </PopoverTrigger>
          </span>
        </TooltipTrigger>
        <TooltipContent side="bottom" id={blocked ? "export-blocked" : undefined}>
          {blocked ?? "Download this session as a file"}
        </TooltipContent>
      </Tooltip>
      <PopoverContent align="end" className="w-72 gap-0 p-0">
        <p className="border-b px-3 py-2 text-xs text-pretty text-muted-foreground">
          {running
            ? "A run is going: the file has everything saved so far, without the reply in progress."
            : "Download the whole conversation, tool calls included."}
        </p>
        <ul className="flex flex-col py-1">
          {FORMATS.map(({ format, label, hint, Icon }) => {
            const busy = download.isPending && download.variables === format;
            return (
              <li key={format}>
                <button
                  type="button"
                  disabled={download.isPending}
                  aria-busy={busy}
                  onClick={() => download.mutate(format)}
                  className="flex w-full items-start gap-2.5 px-3 py-2 text-left transition-colors duration-150 hover:bg-accent focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-ring disabled:cursor-not-allowed disabled:opacity-60"
                >
                  {busy ? (
                    <LoaderCircle className="mt-0.5 size-4 shrink-0 animate-spin" strokeWidth={1.75} aria-hidden />
                  ) : (
                    <Icon className="mt-0.5 size-4 shrink-0" strokeWidth={1.75} aria-hidden />
                  )}
                  <span className="flex flex-col">
                    <span className="text-[12.5px] font-semibold">{busy ? "Preparing file…" : label}</span>
                    <span className="text-xs text-muted-foreground">{hint}</span>
                  </span>
                </button>
              </li>
            );
          })}
        </ul>
        {download.isError && (
          <p role="alert" className="border-t px-3 py-2 text-xs text-pretty text-destructive">
            Couldn&apos;t export ({download.error.message.replace(/\.$/, "")}). Try again.
          </p>
        )}
      </PopoverContent>
    </Popover>
  );
}
