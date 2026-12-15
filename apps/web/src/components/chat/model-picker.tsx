"use client";

import { Brain, ChevronsUpDown, Eye, LoaderCircle } from "lucide-react";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from "@/components/ui/command";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { ModelInfo, ThinkingLevel } from "@/lib/api/client";
import { useModels, useUpdateSession } from "@/lib/api/queries";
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
 * The trigger reads "Sonnet 4.5 · High"; the menu searches models and sets the thinking level for the next run.
 */
export function ModelPicker({
  sessionId,
  model,
  thinking,
  running,
}: {
  sessionId: string;
  model: string;
  thinking: ThinkingLevel;
  running: boolean;
}) {
  const [open, setOpen] = useState(false);
  const catalog = useModels();
  const update = useUpdateSession(sessionId);

  const models = catalog.data?.models ?? [];
  const favoriteIds = new Set(catalog.data?.favorites ?? []);
  // Configured order, and only ids the catalog knows, so a stale favourite doesn't show up as a blank row.
  const favorites = (catalog.data?.favorites ?? []).flatMap((id) => models.find((m) => m.id === id) ?? []);
  // Favourites are left out of "All models": cmdk needs each item's value to be unique.
  const rest = models.filter((m) => !favoriteIds.has(m.id));

  // While a switch is on its way the trigger already shows it, with a spinner, so the click visibly landed.
  const shownModel = update.isPending && update.variables.model ? update.variables.model : model;
  const shownLevel = (update.isPending ? update.variables.thinking_level : undefined) ?? thinking;
  const info = models.find((m) => m.id === shownModel);
  // Still offered when a level is set, so a session moved to a model that can't reason can turn it back off.
  const offersThinking = (info?.reasoning ?? false) || shownLevel !== "off";
  // OpenRouter names lead with the maker ("DeepSeek: DeepSeek V4 Flash"); the trigger drops it to fit.
  const shortName = info ? info.name.replace(/^[^:]+:\s*/, "") : shownModel;
  const levelLabel = LEVELS.find((l) => l.level === shownLevel)?.label ?? shownLevel;
  // The API refuses changes mid-run: the run read them when it started.
  const blocked = running ? "Wait for the agent to finish to switch the model or thinking" : null;

  function selectModel(id: string) {
    if (id === model) return setOpen(false);
    update.mutate({ model: id }, { onSuccess: () => setOpen(false) });
  }

  function selectLevel(level: ThinkingLevel) {
    if (level === thinking) return;
    // The menu stays open: a level is often picked right after a model.
    update.mutate({ thinking_level: level });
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
                disabled={blocked !== null || update.isPending}
                aria-label={`Model: ${info?.name ?? shownModel}${offersThinking ? `, thinking ${levelLabel}` : ""}`}
                aria-describedby={blocked ? "model-blocked-reason" : undefined}
              >
                <span className="truncate">{shortName}</span>
                {offersThinking && shownLevel !== "off" && (
                  <span className="shrink-0 text-muted-foreground">· {levelLabel}</span>
                )}
                {update.isPending ? <LoaderCircle className="animate-spin" /> : <ChevronsUpDown />}
              </Button>
            </PopoverTrigger>
          </span>
        </TooltipTrigger>
        <TooltipContent side="top" id={blocked ? "model-blocked-reason" : undefined}>
          {blocked ?? "Switch the model, or how hard it thinks"}
        </TooltipContent>
      </Tooltip>
      <PopoverContent align="start" side="top" className="w-96 p-0">
        {/* Opens on the current model, so the list starts scrolled to it. */}
        <Command defaultValue={model}>
          <CommandInput placeholder="Search models…" />
          {update.isError && (
            <p role="alert" className="px-3 pt-2 text-xs text-destructive">
              {update.error.message}
            </p>
          )}
          <CommandList className="max-h-64">
            {catalog.isPending && (
              <p role="status" className="py-6 text-center text-sm text-muted-foreground">
                Loading models…
              </p>
            )}
            {catalog.isError && (
              <p className="px-3 py-6 text-center text-sm text-pretty text-destructive">{catalog.error.message}</p>
            )}
            {catalog.isSuccess && <CommandEmpty>No model matches.</CommandEmpty>}
            {favorites.length > 0 && (
              <CommandGroup heading="Favorites">
                {favorites.map((m) => (
                  <ModelItem key={m.id} model={m} current={m.id === model} onSelect={selectModel} />
                ))}
              </CommandGroup>
            )}
            {rest.length > 0 && (
              <CommandGroup heading="All models">
                {rest.map((m) => (
                  <ModelItem key={m.id} model={m} current={m.id === model} onSelect={selectModel} />
                ))}
              </CommandGroup>
            )}
          </CommandList>
        </Command>
        {/* A legend for the row icons and prices, since neither explains itself. */}
        <p className="flex flex-wrap items-center gap-x-3 gap-y-1 border-t px-3 py-1.5 text-[11px] text-muted-foreground">
          <span className="flex items-center gap-1">
            <Eye className="size-3" aria-hidden /> sees images
          </span>
          <span className="flex items-center gap-1">
            <Brain className="size-3" aria-hidden /> can think
          </span>
          <span>$ per million tokens in / out</span>
        </p>
        {offersThinking ? (
          <ThinkingLevels level={shownLevel} pending={update.isPending} onSelect={selectLevel} />
        ) : (
          <p className="border-t px-3 py-2 text-xs text-pretty text-muted-foreground">
            {info ? `${info.name} doesn't take a thinking level.` : "Thinking depends on the model."}
          </p>
        )}
      </PopoverContent>
    </Popover>
  );
}

// The thinking row under the model list: five square segments, the current one in yellow, its hint below.
function ThinkingLevels({
  level,
  pending,
  onSelect,
}: {
  level: ThinkingLevel;
  pending: boolean;
  onSelect: (level: ThinkingLevel) => void;
}) {
  const hint = LEVELS.find((l) => l.level === level)?.hint;
  return (
    <div className="flex flex-col gap-1.5 border-t px-3 py-2.5">
      <p id="thinking-label" className="font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
        Thinking
      </p>
      <div role="radiogroup" aria-labelledby="thinking-label" className="grid grid-cols-5">
        {LEVELS.map((l) => {
          const checked = l.level === level;
          return (
            <button
              key={l.level}
              type="button"
              role="radio"
              aria-checked={checked}
              disabled={pending}
              onClick={() => onSelect(l.level)}
              className={cn(
                // Shared borders: each segment draws its right edge, the first also its left (DESIGN.md grids).
                "h-7 border-y border-r border-input text-xs transition-colors first:border-l focus-visible:relative focus-visible:outline-2 focus-visible:outline-ring disabled:opacity-60",
                checked ? "bg-primary font-semibold text-primary-foreground" : "bg-card hover:bg-accent",
              )}
            >
              {l.label}
            </button>
          );
        })}
      </div>
      <p className="text-xs text-pretty text-muted-foreground">{hint}</p>
    </div>
  );
}

// One row: name and what it can do, then id and context size; prices on the right. The check mark comes from data-checked.
function ModelItem({ model, current, onSelect }: { model: ModelInfo; current: boolean; onSelect: (id: string) => void }) {
  return (
    <CommandItem value={model.id} keywords={[model.name]} data-checked={current} onSelect={onSelect}>
      <div className="min-w-0 flex-1">
        <p className="flex items-center gap-1.5">
          <span className="truncate">{model.name}</span>
          {/* What the model can do, at a glance; the labels are for screen readers and the hover title. */}
          {model.image_input && (
            <Eye className="size-3.5 shrink-0 text-muted-foreground" aria-label="Sees images" role="img" />
          )}
          {model.reasoning && (
            <Brain className="size-3.5 shrink-0 text-muted-foreground" aria-label="Can think" role="img" />
          )}
        </p>
        <p className="truncate font-mono text-xs text-muted-foreground">
          {model.id}
          {model.context_length ? ` · ${formatContext(model.context_length)}` : ""}
        </p>
      </div>
      <span className="shrink-0 text-xs text-muted-foreground tabular-nums">
        {formatPrice(model.input_price, model.output_price)}
      </span>
    </CommandItem>
  );
}

// 1048576 -> "1M", 200000 -> "200K".
function formatContext(tokens: number): string {
  return tokens >= 1_000_000 ? `${+(tokens / 1_000_000).toFixed(1)}M` : `${Math.round(tokens / 1000)}K`;
}

// "$3 / $15", "Free", or "Varies" for routers whose price depends on the model they pick.
function formatPrice(input: number | null, output: number | null): string {
  if (input === null || output === null) return "Varies";
  if (input === 0 && output === 0) return "Free";
  return `$${+input.toFixed(2)} / $${+output.toFixed(2)}`;
}
