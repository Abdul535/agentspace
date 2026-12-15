"use client";

import { ArrowUp, CircleAlert, ImagePlus, Loader2, Square, X } from "lucide-react";
import { type ReactNode, useRef, useState } from "react";

import { COMMAND_MENU_ID, CommandMenu, commandOptionId } from "@/components/chat/command-menu";
import { imageOutline } from "@/components/chat/image-thumbnails";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { CommandInfo } from "@/lib/api/client";
import { useCommands, useExpandCommand } from "@/lib/api/queries";
import type { QueuedMessage, QueueKind } from "@/lib/api/use-agent-run";
import { filterCommands, looksLikeCommand, menuQuery } from "@/lib/commands";
import { cn } from "@/lib/utils";

// The server's limits (ADR-015), checked here too so the user hears about them before sending.
const MAX_IMAGES = 5;
const MAX_IMAGE_BYTES = 10 * 1024 * 1024;

// A file as a `data:` URL, the form the API takes and an <img> can show.
function readAsDataUrl(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result as string);
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(file);
  });
}

// What the attach button's tooltip says: what it does, or why it's off right now.
function attachHint(canAttach: boolean, running: boolean): string {
  if (!canAttach) return "This model can't see images. Pick one that can in the model menu.";
  if (running) return "Images go with your next prompt. Wait for this run to finish.";
  return "Attach images (or paste or drop them)";
}

/**
 * Prompt input. Idle: Enter sends, Shift+Enter adds a line. While a run is going,
 * Enter steers it (read after the current turn) and Alt+Enter queues a follow-up
 * (read once it would stop); the button stops the run. Images can be pasted, dropped or
 * attached when the model can see them (ADR-015); they go with the next prompt, not with steering.
 * A leading `/` opens the command menu, and a `/name args` is expanded on the server before it is sent (ADR-044).
 * `controls` (the model and approval pickers) sit in a row under the input, next to what they affect.
 */
export function Composer({
  value,
  onChange,
  running,
  canAttach,
  queued,
  onSend,
  onQueue,
  onStop,
  blockedReason = null,
  controls,
}: {
  value: string;
  onChange: (value: string) => void;
  running: boolean;
  /** False when the catalog says the session's model can't see images. */
  canAttach: boolean;
  queued: QueuedMessage[];
  onSend: (content: string, images: string[]) => void;
  onQueue: (kind: QueueKind, content: string) => void;
  onStop: () => void;
  /** Why nothing can be sent right now (e.g. no API key saved), shown on the send button; null when it can. */
  blockedReason?: string | null;
  /** Settings for the next message, shown under the input; nothing when left out. */
  controls?: ReactNode;
}) {
  const [images, setImages] = useState<string[]>([]);
  const [attachError, setAttachError] = useState<string | null>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const textarea = useRef<HTMLTextAreaElement>(null);
  const expand = useExpandCommand();
  const [commandError, setCommandError] = useState<string | null>(null);
  // The `/` menu is open while only a command name is typed, until Escape closes it for that exact text.
  const [dismissedAt, setDismissedAt] = useState<string | null>(null);
  const [active, setActive] = useState(0);
  const query = menuQuery(value);
  const menuOpen = query !== null && dismissedAt !== value;
  const commands = useCommands(menuOpen);
  const matches = query !== null && commands.data ? filterCommands(commands.data, query) : [];
  const activeIndex = Math.min(active, Math.max(matches.length - 1, 0));
  const attachable = canAttach && !running;
  const canSend = !running && !blockedReason && !expand.isPending && (value.trim().length > 0 || images.length > 0);

  // Typing replaces the text; any refusal of the old text no longer applies.
  function change(next: string) {
    onChange(next);
    setCommandError(null);
    setActive(0);
  }

  // Fills in the picked command and a space, ready for its arguments.
  function pick(command: CommandInfo) {
    change(`/${command.name} `);
    textarea.current?.focus();
  }

  // Adds the image files among `files`, within the server's count and size limits.
  async function addFiles(files: File[]) {
    const picked = files.filter((file) => file.type.startsWith("image/"));
    if (picked.length === 0) return;
    const fitting = picked.filter((file) => file.size <= MAX_IMAGE_BYTES).slice(0, MAX_IMAGES - images.length);
    const urls = await Promise.all(fitting.map(readAsDataUrl));
    setImages((current) => [...current, ...urls].slice(0, MAX_IMAGES));
    setAttachError(
      fitting.length < picked.length ? `Up to ${MAX_IMAGES} images, ${MAX_IMAGE_BYTES / 1024 / 1024} MB each.` : null,
    );
  }

  // Sends the text and images, or queues the text alone while a run is going; a command is expanded first.
  async function submit(kind: QueueKind) {
    if (expand.isPending) return;
    let content = value.trim();
    if (!running && blockedReason) return;
    // Checked on the untrimmed text: a leading space is how the user sends "/something" as plain text.
    if (looksLikeCommand(value)) {
      try {
        content = (await expand.mutateAsync(value.trimEnd())).text;
      } catch (error) {
        setCommandError(error instanceof Error ? error.message : "Couldn't run this command.");
        return;
      }
    }
    if (running) {
      if (!content) return;
      onQueue(kind, content);
    } else {
      if (blockedReason || (!content && images.length === 0)) return;
      onSend(content, images);
      setImages([]);
      setAttachError(null);
    }
    onChange("");
  }

  return (
    <div className="flex flex-col gap-2">
      {queued.length > 0 && (
        <ul className="flex flex-col gap-1" aria-label="Queued messages">
          {queued.map((q, i) => (
            <li key={i} className="flex min-w-0 items-center gap-2 text-sm text-muted-foreground">
              <Badge variant="outline">{q.kind === "steer" ? "After this turn" : "When done"}</Badge>
              <span className="truncate">{q.content}</span>
            </li>
          ))}
        </ul>
      )}
      {images.length > 0 && (
        <ul className="flex flex-wrap gap-2" aria-label="Attached images">
          {images.map((src, index) => (
            <li key={index} className="relative">
              {/* eslint-disable-next-line @next/next/no-img-element -- a local data: URL; next/image can't optimize it. */}
              <img src={src} alt={`Attachment ${index + 1}`} className={cn("size-16 rounded-lg object-cover", imageOutline)} />
              <Button
                type="button"
                size="icon-xs"
                variant="secondary"
                className="absolute -top-1.5 -right-1.5 rounded-full shadow-sm after:absolute after:-inset-2"
                aria-label={`Remove attachment ${index + 1}`}
                onClick={() => setImages((current) => current.filter((_, i) => i !== index))}
              >
                <X />
              </Button>
            </li>
          ))}
        </ul>
      )}
      {attachError && <p className="text-sm text-destructive">{attachError}</p>}
      {commandError && (
        <p id="command-error" role="alert" className="flex items-start gap-1.5 text-sm text-pretty text-destructive">
          <CircleAlert className="mt-0.5 size-4 shrink-0" />
          {commandError}
        </p>
      )}
      <form
        className="relative"
        onSubmit={(event) => {
          event.preventDefault();
          void submit("steer");
        }}
        onDragOver={(event) => {
          if (attachable) event.preventDefault();
        }}
        onDrop={(event) => {
          if (!attachable) return;
          event.preventDefault();
          void addFiles([...event.dataTransfer.files]);
        }}
      >
        <input
          ref={fileInput}
          type="file"
          accept="image/png,image/jpeg,image/gif,image/webp"
          multiple
          hidden
          onChange={(event) => {
            void addFiles([...(event.target.files ?? [])]);
            event.target.value = ""; // so picking the same file again still fires
          }}
        />
        {menuOpen && (
          <CommandMenu
            query={query}
            items={matches}
            total={commands.data?.length ?? 0}
            active={activeIndex}
            status={commands.status}
            error={commands.error?.message ?? null}
            onRetry={() => void commands.refetch()}
            onHover={setActive}
            onPick={pick}
          />
        )}
        <Textarea
          ref={textarea}
          value={value}
          // Read-only while a command expands, so nothing typed meanwhile is lost when the input clears.
          readOnly={expand.isPending}
          role={menuOpen ? "combobox" : undefined}
          aria-expanded={menuOpen ? true : undefined}
          aria-controls={menuOpen && matches.length > 0 ? COMMAND_MENU_ID : undefined}
          aria-activedescendant={menuOpen && matches.length > 0 ? commandOptionId(activeIndex) : undefined}
          aria-autocomplete={menuOpen ? "list" : undefined}
          aria-invalid={commandError ? true : undefined}
          aria-describedby={commandError ? "command-error" : undefined}
          onChange={(event) => change(event.target.value)}
          onPaste={(event) => {
            const files = [...event.clipboardData.files].filter((file) => file.type.startsWith("image/"));
            // Only an image paste is taken over; pasting text works as usual.
            if (!attachable || files.length === 0) return;
            event.preventDefault();
            void addFiles(files);
          }}
          onKeyDown={(event) => {
            if (event.nativeEvent.isComposing) return;
            if (menuOpen) {
              if (event.key === "Escape") {
                event.preventDefault();
                setDismissedAt(value);
                return;
              }
              if (matches.length > 0) {
                if (event.key === "ArrowDown" || event.key === "ArrowUp") {
                  event.preventDefault();
                  const step = event.key === "ArrowDown" ? 1 : -1;
                  setActive((activeIndex + step + matches.length) % matches.length);
                  return;
                }
                if (event.key === "Tab" || (event.key === "Enter" && !event.shiftKey)) {
                  event.preventDefault();
                  pick(matches[activeIndex]);
                  return;
                }
              }
            }
            if (event.key === "Enter" && !event.shiftKey) {
              event.preventDefault();
              void submit(event.altKey ? "follow_up" : "steer");
            }
          }}
          placeholder={
            running
              ? "Steer the agent: Enter adds it after this turn, Alt+Enter when it's done…"
              : "Ask the agent to read or write files… Type / for your saved prompts."
          }
          aria-label="Message"
          rows={3}
          className="max-h-60 resize-none pr-24"
          autoFocus
        />
        <Tooltip>
          {/* A span keeps the tooltip working: a disabled button gets no hover events. */}
          <TooltipTrigger asChild>
            <span className="absolute right-12 bottom-2" tabIndex={attachable ? undefined : 0}>
              <Button
                type="button"
                size="icon"
                variant="ghost"
                disabled={!attachable}
                onClick={() => fileInput.current?.click()}
                aria-label="Attach images"
                aria-describedby={attachable ? undefined : "attach-disabled-reason"}
              >
                <ImagePlus />
              </Button>
            </span>
          </TooltipTrigger>
          <TooltipContent side="top" id={attachable ? undefined : "attach-disabled-reason"}>
            {attachHint(canAttach, running)}
          </TooltipContent>
        </Tooltip>
        {running ? (
          <Button
            type="button"
            size="icon"
            variant="secondary"
            className="absolute right-2 bottom-2"
            onClick={onStop}
            aria-label="Stop"
          >
            <Square className="fill-current" />
          </Button>
        ) : (
          <Tooltip>
            <TooltipTrigger asChild>
              <span className="absolute right-2 bottom-2" tabIndex={blockedReason ? 0 : undefined}>
                <Button
                  type="submit"
                  size="icon"
                  disabled={!canSend}
                  aria-label={expand.isPending ? "Expanding command" : "Send"}
                  aria-describedby={blockedReason ? "send-blocked-reason" : undefined}
                >
                  {expand.isPending ? <Loader2 className="animate-spin" /> : <ArrowUp />}
                </Button>
              </span>
            </TooltipTrigger>
            <TooltipContent side="top" id={blockedReason ? "send-blocked-reason" : undefined}>
              {blockedReason ??
                (expand.isPending
                  ? "Filling in your command…"
                  : canSend
                    ? "Send (Enter)"
                    : "Type a message or attach an image to send")}
            </TooltipContent>
          </Tooltip>
        )}
      </form>
      {controls && <div className="-mt-1 -ml-2 flex min-w-0 flex-wrap items-center gap-1">{controls}</div>}
    </div>
  );
}
