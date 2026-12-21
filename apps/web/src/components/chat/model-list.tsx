"use client";

import { RotateCw } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Command, CommandEmpty, CommandGroup, CommandInput, CommandItem, CommandList } from "@/components/ui/command";
import type { ModelInfo } from "@/lib/api/client";
import { useModels } from "@/lib/api/queries";

// A model's name without its maker: "Anthropic: Claude Sonnet 5.5" -> "Claude Sonnet 5.5".
export function modelName(model: ModelInfo): string {
  return model.name.replace(/^[^:]+:\s*/, "");
}

// A model id's name from the catalog (`useModels().data?.models`); the id itself until it loads or once it's gone.
export function modelNameFor(id: string, models: ModelInfo[] | undefined): string {
  const model = models?.find((m) => m.id === id);
  return model ? modelName(model) : id;
}

/** The models on offer, as a searchable list of names with a check on the current one (ADR-071). */
export function ModelList({
  value,
  onSelect,
  disabled = false,
}: {
  /** The current model's id; it may be one no longer offered, and then nothing is checked. */
  value: string;
  onSelect: (id: string) => void;
  /** While a choice is being saved, so a second click can't race the first. */
  disabled?: boolean;
}) {
  const catalog = useModels();
  const models = catalog.data?.models ?? [];
  const offered = (catalog.data?.offered ?? []).flatMap((id) => models.find((m) => m.id === id) ?? []);

  return (
    // Opens on the current model, so the list starts scrolled to it.
    <Command defaultValue={value}>
      <CommandInput placeholder="Search models…" />
      <CommandList className="max-h-64">
        {catalog.isPending && (
          <p role="status" className="py-6 text-center text-sm text-muted-foreground">
            Loading models…
          </p>
        )}
        {catalog.isError && (
          <div role="alert" className="flex flex-col items-center gap-2 px-3 py-6 text-center text-sm">
            <p className="text-pretty text-destructive">Couldn&apos;t load the models: {catalog.error.message}</p>
            <Button type="button" size="sm" variant="outline" onClick={() => void catalog.refetch()}>
              <RotateCw data-icon="inline-start" />
              Retry
            </Button>
          </div>
        )}
        {catalog.isSuccess && (
          <CommandEmpty>{offered.length > 0 ? "No model matches." : "No models available right now."}</CommandEmpty>
        )}
        {offered.length > 0 && (
          <CommandGroup>
            {offered.map((m) => (
              <CommandItem
                key={m.id}
                value={m.id}
                keywords={[m.name]}
                data-checked={m.id === value}
                disabled={disabled}
                onSelect={onSelect}
              >
                <span className="truncate">{modelName(m)}</span>
                {m.id === value && <span className="sr-only">(current)</span>}
              </CommandItem>
            ))}
          </CommandGroup>
        )}
      </CommandList>
    </Command>
  );
}
