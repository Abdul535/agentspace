"use client";

import { ArrowUp, BookOpen, Bot, CircleAlert, FileText, ImagePlus, Loader2, Square, X } from "lucide-react";
import { type Dispatch, type ReactNode, type SetStateAction, useRef, useState } from "react";

import { COMMAND_MENU_ID, CommandMenu, commandOptionId } from "@/components/chat/command-menu";
import { imageOutline } from "@/components/chat/image-thumbnails";
import {
  MENTION_MENU_ID,
  MentionMenu,
  type MentionOption,
  type MentionRules,
  mentionOptionId,
  useMentionOptions,
} from "@/components/chat/mention-menu";
import { SwapIcon } from "@/components/swap-icon";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { CommandInfo } from "@/lib/api/client";
import { useCommands, useExpandCommand } from "@/lib/api/queries";
import type { QueuedMessage, QueueKind } from "@/lib/api/use-agent-run";
import { filterCommands, looksLikeCommand, menuQuery } from "@/lib/commands";
import {
  type MentionPick,
  insertPick,
  keepPresent,
  mentionQueryAt,
  pickKey,
  pickLabel,
  removeToken,
} from "@/lib/mentions";
import { cn } from "@/lib/utils";

// The chip icon for each kind of mention (ADR-064).
const MENTION_ICONS = { file: FileText, skill: BookOpen, agent: Bot } as const;
// Stands in when mentions are off, so the options hook is always called the same way.
const EMPTY_RULES: MentionRules = { sessionId: null, agent: null, handOffBlocked: null };

// The server's limits (ADR-015), checked here too so the user hears about them before sending.
const MAX_IMAGES = 5;
const MAX_IMAGE_BYTES = 10 * 1024 * 1024;

// Puts focus in the page's message box: for a card that closes while the user's focus is in it, so focus isn't dropped.
export function focusComposer() {
  document.querySelector<HTMLTextAreaElement>("textarea[data-composer]")?.focus({ preventScroll: true });
}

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
function attachHint(canAttach: boolean, running: boolean, sending: boolean, group: boolean): string {
  if (group) return "Group chats take text only for now.";
  if (!canAttach) return "This model can't see images. Pick one that can in the model menu.";
  if (running) return "Images go with your next prompt. Wait for this run to finish.";
  if (sending) return "Your message is on its way. Wait for the chat to open.";
  return "Attach images (or paste or drop them)";
}

/**
 * Prompt input. Idle: Enter sends, Shift+Enter adds a line. While a run is going,
 * Enter steers it (read after the current turn) and Alt+Enter queues a follow-up
 * (read once it would stop); the button stops the run. Images can be pasted, dropped or
 * attached when the model can see them (ADR-015); they go with the next prompt, not with steering.
 * A leading `/` opens the command menu, and a `/name args` is expanded on the server before it is sent (ADR-044).
 * `controls` (the model and approval pickers) sit in a row under the input, next to what they affect.
 * An `@` opens the mention menu (ADR-064): a pick leaves its `@token` in the text and a chip above the input, and
 * goes with the next prompt; deleting the token or the chip drops it. Mentions are off while a run goes.
 * Escape stops a run, like the Stop button.
 * In a group (`mentionRules.members`, ADR-110) `@` picks who answers, also while the agents talk; it takes no images.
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
  stopping = false,
  sending = false,
  blockedReason = null,
  controls,
  images,
  onImagesChange: setImages,
  mentions = [],
  onMentionsChange,
  mentionRules = null,
}: {
  value: string;
  onChange: (value: string) => void;
  running: boolean;
  /** False when the catalog says the session's model can't see images. */
  canAttach: boolean;
  queued: QueuedMessage[];
  onSend: (content: string, images: string[], mentions: MentionPick[]) => void;
  onQueue: (kind: QueueKind, content: string) => void;
  onStop: () => void;
  /** Stop was pressed and the server hasn't confirmed it yet: the button spins and can't be pressed again. */
  stopping?: boolean;
  /** The message sent is on its way to a chat being made for it (ADR-097): the box shows it read-only, Send spins. */
  sending?: boolean;
  /** Why nothing can be sent right now (e.g. no API key saved), shown on the send button; null when it can. */
  blockedReason?: string | null;
  /** Settings for the next message, shown under the input; nothing when left out. */
  controls?: ReactNode;
  /** The images going with the next prompt, as `data:` URLs; kept by the parent so a refused send can put them back. */
  images: string[];
  onImagesChange: Dispatch<SetStateAction<string[]>>;
  /** The `@` picks going with the next prompt; kept by the parent so a refused send can put them back. */
  mentions?: MentionPick[];
  onMentionsChange?: (mentions: MentionPick[]) => void;
  /** What this chat may mention; null turns `@` mentions off. */
  mentionRules?: MentionRules | null;
}) {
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
  // The `@query` at the caret opens the mention menu, until Escape closes it for that exact text and caret.
  const [caret, setCaret] = useState(0);
  const group = Boolean(mentionRules?.members);
  const mention = mentionRules && (!running || group) && !menuQuery(value) ? mentionQueryAt(value, caret) : null;
  const mentionKey = mention ? `${mention.start}:${value}` : null;
  const [mentionDismissed, setMentionDismissed] = useState<string | null>(null);
  const mentionOpen = mention !== null && mentionDismissed !== mentionKey;
  const mentionMenu = useMentionOptions(mention?.query ?? "", mentionOpen, mentionRules ?? EMPTY_RULES);
  const mentionActive = Math.min(active, Math.max(mentionMenu.options.length - 1, 0));
  const attachable = canAttach && !running && !sending && !group;
  const canSend =
    !running &&
    !sending &&
    !blockedReason &&
    !expand.isPending &&
    (value.trim().length > 0 || images.length > 0 || mentions.length > 0);

  // Typing replaces the text; any refusal of the old text no longer applies, and a deleted `@token` drops its pick.
  function change(next: string, nextCaret?: number) {
    onChange(next);
    setCommandError(null);
    setActive(0);
    if (nextCaret !== undefined) setCaret(nextCaret);
    if (mentions.length > 0) {
      const kept = keepPresent(mentions, next);
      if (kept.length !== mentions.length) onMentionsChange?.(kept);
    }
  }

  // Swaps the typed `@query` for the pick's token and adds its chip; a disabled row only keeps the menu open.
  function pickMention(option: MentionOption) {
    if (!mention || option.disabled) return;
    const { pick } = option;
    const next = insertPick(value, mention.start, caret, pick);
    change(next.text, next.caret);
    if (pick.kind !== "member" && !mentions.some((m) => pickKey(m) === pickKey(pick))) {
      onMentionsChange?.([...mentions, pick]);
    }
    // After React writes the new value, put the caret just after the inserted token.
    requestAnimationFrame(() => {
      textarea.current?.focus();
      textarea.current?.setSelectionRange(next.caret, next.caret);
    });
  }

  // Fills in the picked command and a space, ready for its arguments.
  function pick(command: CommandInfo) {
    change(`/${command.name} `);
    textarea.current?.focus();
  }

  // Adds the image files among `files`, within the server's count and size limits, and says what was left out.
  async function addFiles(files: File[]) {
    if (files.length === 0) return;
    const picked = files.filter((file) => file.type.startsWith("image/"));
    if (picked.length === 0) {
      setAttachError("Only images can be attached.");
      return;
    }
    const fitting = picked.filter((file) => file.size <= MAX_IMAGE_BYTES).slice(0, MAX_IMAGES - images.length);
    let urls: string[];
    try {
      urls = await Promise.all(fitting.map(readAsDataUrl));
    } catch {
      setAttachError("Couldn't read that image. Try attaching it again.");
      return;
    }
    setImages((current) => [...current, ...urls].slice(0, MAX_IMAGES));
    setAttachError(
      fitting.length < picked.length
        ? `Some images weren't added: up to ${MAX_IMAGES} images, ${MAX_IMAGE_BYTES / 1024 / 1024} MB each.`
        : picked.length < files.length
          ? "Only images can be attached; the other files were left out."
          : null,
    );
  }

  // Sends the text and images, or queues the text alone while a run is going; a command is expanded first.
  async function submit(kind: QueueKind) {
    if (expand.isPending || sending) return;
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
      if (blockedReason || (!content && images.length === 0 && mentions.length === 0)) return;
      onSend(content, images, mentions);
      onMentionsChange?.([]);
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
              <Badge variant="outline">{group ? "After this reply" : q.kind === "steer" ? "After this turn" : "When done"}</Badge>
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
              <img src={src} alt={`Attached image ${index + 1}`} className={cn("size-16 rounded-lg object-cover", imageOutline)} />
              <Button
                type="button"
                size="icon-xs"
                variant="secondary"
                className="absolute -top-1.5 -right-1.5 rounded-full shadow-sm after:absolute after:-inset-2"
                disabled={sending}
                aria-label={`Remove attached image ${index + 1}`}
                onClick={() => setImages((current) => current.filter((_, i) => i !== index))}
              >
                <X />
              </Button>
            </li>
          ))}
        </ul>
      )}
      {mentions.length > 0 && (
        <ul className="flex flex-wrap gap-1.5" aria-label="Mentioned">
          {mentions.map((pick) => {
            const Icon = MENTION_ICONS[pick.kind];
            return (
              <li
                key={pickKey(pick)}
                className="flex max-w-full animate-in items-center gap-1.5 border border-input bg-card py-0.5 pr-0.5 pl-2 text-xs duration-150 fade-in"
              >
                <Icon className="size-3.5 shrink-0 text-muted-foreground" strokeWidth={1.75} />
                <span className="font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
                  {pick.kind}
                </span>
                <span className="truncate font-mono">{pickLabel(pick)}</span>
                <Button
                  type="button"
                  size="icon-xs"
                  variant="ghost"
                  className="relative size-5 after:absolute after:-inset-2"
                  disabled={sending}
                  aria-label={`Remove mention ${pickLabel(pick)}`}
                  onClick={() => {
                    onMentionsChange?.(mentions.filter((m) => pickKey(m) !== pickKey(pick)));
                    onChange(removeToken(value, pick));
                  }}
                >
                  <X />
                </Button>
              </li>
            );
          })}
        </ul>
      )}
      {attachError && (
        <p role="alert" className="text-sm text-pretty text-destructive">
          {attachError}
        </p>
      )}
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
        // Dropped files are always caught here, so a drop never opens the file in place of the app; text drops as usual.
        onDragOver={(event) => {
          if (event.dataTransfer.types.includes("Files")) event.preventDefault();
        }}
        onDrop={(event) => {
          if (!event.dataTransfer.types.includes("Files")) return;
          event.preventDefault();
          if (!attachable) {
            setAttachError(attachHint(canAttach, running, sending, group));
            return;
          }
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
        {mentionOpen && mention && (
          <MentionMenu
            query={mention.query}
            groups={mentionMenu.groups}
            active={mentionActive}
            searching={mentionMenu.searching}
            truncated={mentionMenu.truncated}
            onHover={setActive}
            onPick={pickMention}
          />
        )}
        <Textarea
          ref={textarea}
          value={value}
          // Read-only while a command expands, so nothing typed meanwhile is lost when the input clears.
          readOnly={expand.isPending || sending}
          role={menuOpen || mentionOpen ? "combobox" : undefined}
          aria-expanded={menuOpen || mentionOpen ? true : undefined}
          aria-controls={
            menuOpen && matches.length > 0
              ? COMMAND_MENU_ID
              : mentionOpen && mentionMenu.options.length > 0
                ? MENTION_MENU_ID
                : undefined
          }
          aria-activedescendant={
            menuOpen && matches.length > 0
              ? commandOptionId(activeIndex)
              : mentionOpen && mentionMenu.options.length > 0
                ? mentionOptionId(mentionActive)
                : undefined
          }
          aria-autocomplete={menuOpen || mentionOpen ? "list" : undefined}
          aria-invalid={commandError ? true : undefined}
          aria-describedby={commandError ? "command-error" : undefined}
          onChange={(event) => change(event.target.value, event.target.selectionStart)}
          onSelect={(event) => setCaret(event.currentTarget.selectionStart)}
          onPaste={(event) => {
            const files = [...event.clipboardData.files].filter((file) => file.type.startsWith("image/"));
            // Only an image paste is taken over; pasting text works as usual.
            if (!attachable || files.length === 0) return;
            event.preventDefault();
            void addFiles(files);
          }}
          onKeyDown={(event) => {
            if (event.nativeEvent.isComposing) return;
            if (mentionOpen && mentionKey) {
              if (event.key === "Escape") {
                event.preventDefault();
                setMentionDismissed(mentionKey);
                return;
              }
              const count = mentionMenu.options.length;
              if (count > 0) {
                if (event.key === "ArrowDown" || event.key === "ArrowUp") {
                  event.preventDefault();
                  const step = event.key === "ArrowDown" ? 1 : -1;
                  setActive((mentionActive + step + count) % count);
                  return;
                }
                if (event.key === "Tab" || (event.key === "Enter" && !event.shiftKey)) {
                  event.preventDefault();
                  pickMention(mentionMenu.options[mentionActive]);
                  return;
                }
              }
            }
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
            if (event.key === "Escape" && running) {
              event.preventDefault();
              if (!stopping) onStop();
              return;
            }
            if (event.key === "Enter" && !event.shiftKey) {
              event.preventDefault();
              void submit(event.altKey ? "follow_up" : "steer");
            }
          }}
          placeholder={
            group
              ? running
                ? "Say something: they read it after the reply being written. Esc stops them."
                : "Message the group… Type @ to choose who answers."
              : running
                ? "Steer the agent: Enter adds it after this turn, Alt+Enter when it's done. Esc stops it."
                : mentionRules
                  ? mentionRules.sessionId === null
                    ? "Ask the agent… Type / for saved prompts, @ to mention a skill or agent."
                    : "Ask the agent… Type / for saved prompts, @ to mention a file, skill or agent."
                  : "Ask the agent to read or write files… Type / for your saved prompts."
          }
          aria-label="Message"
          data-composer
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
            {attachHint(canAttach, running, sending, group)}
          </TooltipContent>
        </Tooltip>
        {/* One button for Send and Stop, so a run starting or ending swaps its icon in place instead of popping a new
            button in. A span keeps the tooltip working: a disabled button gets no hover events. */}
        <Tooltip>
          <TooltipTrigger asChild>
            <span className="absolute right-2 bottom-2" tabIndex={!running && (blockedReason || sending) ? 0 : undefined}>
              <Button
                type={running ? "button" : "submit"}
                size="icon"
                variant={running ? "secondary" : "default"}
                className="relative"
                disabled={running ? stopping : !canSend}
                // A double-click on Send would land its second click on Stop once the run starts: only a click of
                // its own stops (a key press counts 0 clicks).
                onClick={running ? (event) => event.detail <= 1 && onStop() : undefined}
                aria-label={
                  running
                    ? stopping
                      ? "Stopping the agent"
                      : "Stop the agent"
                    : sending
                      ? "Starting your chat"
                      : expand.isPending
                        ? "Filling in your command"
                        : "Send"
                }
                aria-describedby={!running && (blockedReason || sending) ? "send-blocked-reason" : undefined}
              >
                <SwapIcon shown={!running && !expand.isPending && !sending}>
                  <ArrowUp />
                </SwapIcon>
                <SwapIcon shown={running && !stopping}>
                  <Square className="fill-current" />
                </SwapIcon>
                <SwapIcon shown={stopping || (!running && (expand.isPending || sending))}>
                  <Loader2 className="animate-spin" />
                </SwapIcon>
              </Button>
            </span>
          </TooltipTrigger>
          <TooltipContent side="top" id={!running && (blockedReason || sending) ? "send-blocked-reason" : undefined}>
            {running
              ? stopping
                ? "Stopping the agent…"
                : "Stop the agent (Esc)"
              : sending
                ? "Starting your chat…"
                : (blockedReason ??
                (expand.isPending
                  ? "Filling in your command…"
                  : canSend
                    ? "Send (Enter)"
                    : "Type a message, mention something or attach an image to send"))}
          </TooltipContent>
        </Tooltip>
      </form>
      {controls && <div className="-mt-1 -ml-2 flex min-w-0 flex-wrap items-center gap-1">{controls}</div>}
    </div>
  );
}
