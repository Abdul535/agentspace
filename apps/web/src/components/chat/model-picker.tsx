"use client";

import { ChevronsUpDown, LoaderCircle } from "lucide-react";
import { useState } from "react";

import { ModelList, modelName } from "@/components/chat/model-list";
import type { SettingsEditor } from "@/components/chat/settings-editor";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { ThinkingLevel } from "@/lib/api/client";
import { useModels } from "@/lib/api/queries";
import { cn } from "@/lib/utils";

// Every level the API takes, lightest first, with what each one asks of the model (ADR-012).
const LEVELS: { level: ThinkingLevel; label: string; hint: string }[] = [
  { level: "off", label: "Default", hint: "The model's own default; some models think anyway" },
  { level: "minimal", label: "Minimal", hint: "Barely thinks before answering" },
  { level: "low", label: "Low", hint: "Quick reasoning" },
  { level: "medium", label: "Medium", hint: "Balanced" },
  { level: "high", label: "High", hint: "Thinks hard: slower, and uses more tokens" },
];

/**
 * The session's model and how hard it thinks, as one control on the message box (ADR-005, ADR-012).
 * The trigger reads "Sonnet 4.5 · High"; the menu lists model names (ADR-071) and sets the thinking level for the next run.
 */
export function ModelPicker({
  editor: update,
  model,
  thinking,
  running,
}: {
  /** Saves a pick: on the chat, or for the chat its first message makes (ADR-097). */
  editor: SettingsEditor;
  model: string;
  thinking: ThinkingLevel;
  running: boolean;
}) {
  const [open, setOpen] = useState(false);
  const catalog = useModels();

  // While a switch is on its way the trigger already shows it, with a spinner, so the click visibly landed.
  const shownModel = (update.pending ? update.variables?.model : undefined) ?? model;
  const shownLevel = (update.pending ? update.variables?.thinking_level : undefined) ?? thinking;
  // From every known model, not only those offered: an older chat may be on one we no longer offer.
  const info = catalog.data?.models.find((m) => m.id === shownModel);
  // Still offered when a level is set, so a session moved to a model that can't reason can turn it back off.
  const offersThinking = (info?.reasoning ?? false) || shownLevel !== "off";
  const shortName = info ? modelName(info) : shownModel;
  const levelLabel = LEVELS.find((l) => l.level === shownLevel)?.label ?? shownLevel;
  // The API refuses changes mid-run: the run read them when it started.
  const blocked = running ? "Wait for the agent to finish to switch the model or thinking" : null;

  function selectModel(id: string) {
    if (id === model) return setOpen(false);
    update.apply({ model: id }, () => setOpen(false));
  }

  function selectLevel(level: ThinkingLevel) {
    if (level === thinking) return;
    // The menu stays open: a level is often picked right after a model.
    update.apply({ thinking_level: level });
  }

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <Tooltip>
        {/* A span keeps the tooltip working: a disabled button gets no hover events. */}
        <TooltipTrigger asChild>
          <span tabIndex={blocked ? 0 : undefined} className="min-w-0">
            <PopoverTrigger asChild>
              <Button
                variant="ghost"
                size="sm"
                className="max-w-72 min-w-0"
                disabled={blocked !== null || update.pending}
                aria-label={`Model: ${shortName}${offersThinking ? `, thinking ${levelLabel}` : ""}`}
                aria-describedby={blocked ? "model-blocked-reason" : undefined}
              >
                <span className="truncate">{shortName}</span>
                {offersThinking && shownLevel !== "off" && (
                  <span className="shrink-0 text-muted-foreground">· {levelLabel}</span>
                )}
                {update.pending ? <LoaderCircle className="animate-spin" /> : <ChevronsUpDown />}
              </Button>
            </PopoverTrigger>
          </span>
        </TooltipTrigger>
        <TooltipContent side="top" id={blocked ? "model-blocked-reason" : undefined}>
          {blocked ?? "Switch the model, or how hard it thinks"}
        </TooltipContent>
      </Tooltip>
      <PopoverContent align="start" side="top" className="w-72 gap-0 p-0">
        {update.error !== null && (
          <p role="alert" className="border-b px-3 py-2 text-xs text-pretty text-destructive">
            Couldn&apos;t {update.variables?.model ? "switch the model" : "change the thinking level"}: {update.error}
          </p>
        )}
        <ModelList value={shownModel} onSelect={selectModel} disabled={update.pending} />
        {offersThinking ? (
          <ThinkingLevels level={shownLevel} pending={update.pending} onSelect={selectLevel} />
        ) : (
          <p className="border-t px-3 py-2 text-xs text-pretty text-muted-foreground">
            {info ? `${shortName} doesn't take a thinking level.` : "Thinking depends on the model."}
          </p>
        )}
      </PopoverContent>
    </Popover>
  );
}

// Shared borders: each segment draws its right edge, the first also its left (DESIGN.md grids).
const SEGMENT = "h-7 border-y border-r border-input text-xs first:border-l";

// The thinking row under the model list: five square segments, the current one in yellow, each explained on hover and focus.
function ThinkingLevels({
  level,
  pending,
  onSelect,
}: {
  level: ThinkingLevel;
  pending: boolean;
  onSelect: (level: ThinkingLevel) => void;
}) {
  // A pick made with the keyboard snaps the yellow over at once; a click slides it (DESIGN.md "Motion").
  const [instant, setInstant] = useState(false);
  const index = LEVELS.findIndex((l) => l.level === level);
  // Shows only the current segment of the yellow copy; 20% per segment.
  const clip = index < 0 ? "inset(0 100% 0 0)" : `inset(0 ${(LEVELS.length - 1 - index) * 20}% 0 ${index * 20}%)`;

  return (
    <div className="flex flex-col gap-1.5 border-t px-3 py-2.5">
      <p id="thinking-label" className="font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
        Thinking
      </p>
      <div className="relative">
        <div role="radiogroup" aria-labelledby="thinking-label" className="grid grid-cols-5">
          {LEVELS.map((l) => (
            <Tooltip key={l.level}>
              <TooltipTrigger asChild>
                <button
                  type="button"
                  role="radio"
                  aria-checked={l.level === level}
                  disabled={pending}
                  onClick={(event) => {
                    // A click from Enter or Space has no pointer, so its detail is 0.
                    setInstant(event.detail === 0);
                    onSelect(l.level);
                  }}
                  className={cn(
                    SEGMENT,
                    "bg-card transition-colors hover:bg-accent focus-visible:relative focus-visible:outline-2 focus-visible:outline-ring disabled:opacity-60",
                  )}
                >
                  {l.label}
                </button>
              </TooltipTrigger>
              <TooltipContent side="bottom">{l.hint}</TooltipContent>
            </Tooltip>
          ))}
        </div>
        {/* The yellow: a copy of the row drawn as selected and clipped to the current level. A change slides the clip,
            so the highlight travels and each label turns dark exactly as the yellow reaches it. */}
        <div
          aria-hidden
          className={cn(
            "pointer-events-none absolute inset-0 grid grid-cols-5 bg-primary font-semibold text-primary-foreground",
            "transition-[clip-path] duration-move ease-in-out motion-reduce:transition-none",
            instant && "transition-none",
            pending && "opacity-60",
          )}
          style={{ clipPath: clip }}
        >
          {LEVELS.map((l) => (
            <span key={l.level} className={cn(SEGMENT, "flex items-center justify-center")}>
              {l.label}
            </span>
          ))}
        </div>
      </div>
    </div>
  );
}
