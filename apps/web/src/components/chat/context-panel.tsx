"use client";

import { BookOpen, Brain, ChevronRight, CircleAlert, FileOutput, Loader2, RotateCw } from "lucide-react";
import Link from "next/link";
import type { ReactNode } from "react";

import { LAYERS } from "@/components/chat/memory-cues";
import { sizeLabel } from "@/components/chat/output-card";
import { ToolIcon } from "@/components/chat/tool-call";
import { FileIcon } from "@/components/files/workspace-states";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { Message } from "@/lib/api/client";
import { useModels } from "@/lib/api/queries";
import { PANEL_ENTER, revealCard } from "@/lib/motion";
import { type SessionContext, type WindowUse, sessionContext } from "@/lib/session-context";
import { cn } from "@/lib/utils";

// Above this share of the window the meter turns red: the next turns may need a compaction.
const NEARLY_FULL = 0.85;

/** A token count as people say it: 950, 12.4k, 1.2M. */
export function tokenLabel(tokens: number): string {
  if (tokens < 1000) return String(tokens);
  if (tokens < 1_000_000) return `${(tokens / 1000).toFixed(tokens < 10_000 ? 1 : 0)}k`;
  return `${(tokens / 1_000_000).toFixed(1)}M`;
}

/** How full the model's window is, for the header button's tooltip; null when it can't be said yet. */
export function windowSummary(messages: Message[], limit: number | null | undefined): string | null {
  const use = sessionContext(messages, new Set()).window;
  if (!use) return null;
  if (!limit) return `${tokenLabel(use.tokens)} tokens in context`;
  return `${Math.round((use.tokens / limit) * 100)}% of the context window used`;
}

/**
 * The right-hand Context panel (ADR-064): what this chat put in front of the model and what the agent did with it:
 * the window's fill, the files it showed, the files it read and wrote, the tools it used and the skills it loaded.
 * Derived from the loaded transcript (saved plus live), so it updates with every event of a run.
 */
export function ContextPanel({
  messages,
  loadedPart,
  pendingTools,
  model,
  loading,
  running,
  onOpenFile,
}: {
  messages: Message[];
  /** Says how much of the chat the loaded messages are, while older ones aren't loaded (ADR-077). */
  loadedPart?: ReactNode;
  pendingTools: Set<string>;
  /** The chat's model id, for its window size from the catalog. */
  model: string | null;
  /** The chat itself is still loading. */
  loading: boolean;
  running: boolean;
  /** Opens a workspace file in the Files panel. */
  onOpenFile: (path: string) => void;
}) {
  const context = sessionContext(messages, pendingTools);
  const writes = context.files.filter((f) => f.writes > 0).length;
  const calls = context.tools.reduce((n, t) => n + t.calls, 0);

  return (
    <aside
      id="context-panel"
      aria-label="Context"
      className={cn("hidden w-80 shrink-0 flex-col border-l bg-sidebar lg:flex xl:w-[22rem]", PANEL_ENTER)}
    >
      <header className="flex h-12 shrink-0 items-center gap-2 border-b px-4">
        <h2 className="text-sm font-medium">Context</h2>
        {running && (
          <Tooltip>
            <TooltipTrigger asChild>
              <span
                tabIndex={0}
                className="flex items-center gap-1.5 font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase"
              >
                <span className="size-1.5 animate-pulse rounded-full bg-primary motion-reduce:animate-none" aria-hidden />
                Live
              </span>
            </TooltipTrigger>
            <TooltipContent side="bottom">Updates as the agent works</TooltipContent>
          </Tooltip>
        )}
      </header>
      {loading ? (
        <div className="flex flex-col gap-3 p-4" role="status" aria-label="Loading this chat's context">
          <Skeleton className="h-3 w-24" />
          <Skeleton className="h-2 w-full" />
          <Skeleton className="mt-3 h-3 w-20" />
          <Skeleton className="h-4 w-3/4" />
          <Skeleton className="h-4 w-2/3" />
        </div>
      ) : (
        <div className="min-h-0 flex-1 overflow-y-auto">
          {loadedPart}
          <WindowMeter use={context.window} model={model} />
          <Section title="Outputs" count={context.outputs.length} empty="Charts, documents and other files the agent shows you collect here.">
            {context.outputs.map((file) => (
              <Row
                key={file.id}
                label={`Show ${file.name} in the chat`}
                onClick={() => {
                  const card = document.getElementById(`output-${file.id}`);
                  if (card) revealCard(card);
                }}
                icon={<FileOutput className="size-3.5 text-muted-foreground" strokeWidth={1.75} />}
                name={file.name}
                meta={sizeLabel(file.size)}
              />
            ))}
          </Section>
          <Section
            title="Files"
            count={context.files.length}
            note={context.files.length > 0 ? `${writes} written` : undefined}
            empty="Files the agent reads or writes, and files you mention with @, show here."
          >
            {context.files.map((file) => (
              <Row
                key={file.path}
                label={`Open ${file.path} in Files`}
                onClick={() => onOpenFile(file.path)}
                icon={<FileIcon name={file.path} className="size-3.5 text-muted-foreground" />}
                name={file.path}
                meta={fileMeta(file)}
                strong={file.writes > 0}
              />
            ))}
          </Section>
          <Section title="Tools" count={context.tools.length} note={calls ? `${calls} ${calls === 1 ? "call" : "calls"}` : undefined} empty="No tool calls yet.">
            {context.tools.map((tool) => (
              <li key={tool.name} className="flex items-center gap-2 px-4 py-1 text-xs">
                <ToolIcon name={tool.name} className="size-3.5 shrink-0 text-muted-foreground" />
                <span className="truncate font-mono">{tool.name}</span>
                {tool.running > 0 && <Loader2 className="size-3 shrink-0 animate-spin text-muted-foreground" aria-label="Running" />}
                <span className="ml-auto flex shrink-0 items-center gap-2 tabular-nums">
                  {tool.failed > 0 && <span className="text-destructive">{tool.failed} failed</span>}
                  <span className="text-muted-foreground">×{tool.calls}</span>
                </span>
              </li>
            ))}
          </Section>
          <Section title="Skills" count={context.skills.length} empty="No skills loaded yet. Type @ in the message box to load one.">
            {context.skills.map((skill) => (
              <li key={skill.name} className="flex items-center gap-2 px-4 py-1 text-xs">
                <BookOpen className="size-3.5 shrink-0 text-muted-foreground" strokeWidth={1.75} />
                <span className="truncate font-mono">{skill.name}</span>
                <span className="ml-auto shrink-0 text-muted-foreground">{SKILL_HOW[skill.how]}</span>
              </li>
            ))}
          </Section>
          <Section title="Memory" count={context.memories.length} empty="No memories used in this chat yet.">
            {context.memories.map((memory) => (
              <li key={memory.id} className="flex items-start gap-2 px-4 py-1 text-xs">
                <Brain className="mt-px size-3.5 shrink-0 text-muted-foreground" strokeWidth={1.75} />
                <span className="min-w-0 flex-1 break-words">{memory.content}</span>
                <span className="shrink-0 text-muted-foreground">{LAYERS[memory.scope]}</span>
              </li>
            ))}
            <li className="px-4 pt-1 pb-0.5 text-xs text-muted-foreground">
              <Link href="/memory" className="underline-offset-2 hover:text-foreground hover:underline focus-visible:underline">
                Manage memories
              </Link>
            </li>
          </Section>
        </div>
      )}
    </aside>
  );
}

const SKILL_HOW: Record<SessionContext["skills"][number]["how"], string> = {
  mentioned: "You mentioned it",
  command: "/skill command",
  read: "Agent loaded it",
};

// What happened to a file, shortest first: written, read, or only mentioned.
function fileMeta(file: SessionContext["files"][number]): string {
  const parts = [
    file.writes > 0 && (file.writes === 1 ? "written" : `written ×${file.writes}`),
    file.reads > 0 && (file.reads === 1 ? "read" : `read ×${file.reads}`),
    file.mentioned && "mentioned",
  ].filter(Boolean);
  return parts.join(" · ");
}

// The window meter: tokens used of the model's limit, or why it can't say.
function WindowMeter({ use, model }: { use: WindowUse; model: string | null }) {
  const catalog = useModels();
  const limit = catalog.data?.models.find((m) => m.id === model)?.context_length ?? null;
  const share = use && limit ? Math.min(use.tokens / limit, 1) : null;

  let body: ReactNode;
  if (!use) {
    body = <p className="text-xs text-pretty text-muted-foreground">Empty. Fills as you and the agent talk.</p>;
  } else if (catalog.isPending) {
    body = <Skeleton className="h-2 w-full" />;
  } else if (catalog.isError) {
    body = (
      <div role="alert" className="flex items-center justify-between gap-2 text-xs">
        <span className="flex items-center gap-1.5 text-pretty text-destructive">
          <CircleAlert className="size-3.5 shrink-0" />
          Couldn&apos;t load this model&apos;s limit.
        </span>
        <Button size="xs" variant="outline" onClick={() => void catalog.refetch()}>
          <RotateCw data-icon="inline-start" />
          Retry
        </Button>
      </div>
    );
  } else if (!limit) {
    body = (
      <p className="text-xs text-pretty text-muted-foreground">
        <span className="font-mono text-foreground tabular-nums">{tokenLabel(use.tokens)}</span> tokens. This model&apos;s
        window size isn&apos;t known.
      </p>
    );
  } else {
    const percent = Math.round((share ?? 0) * 100);
    const full = (share ?? 0) >= NEARLY_FULL;
    body = (
      <div className="flex flex-col gap-1.5">
        <div
          role="meter"
          aria-label="Context window used"
          aria-valuemin={0}
          aria-valuemax={limit}
          aria-valuenow={use.tokens}
          aria-valuetext={`${percent}%, ${use.tokens.toLocaleString()} of ${limit.toLocaleString()} tokens`}
          className="h-2 w-full border border-input bg-card"
        >
          <div
            className={cn(
              "h-full origin-left transition-transform duration-move ease-out motion-reduce:transition-none",
              full ? "bg-destructive" : "bg-primary",
            )}
            style={{ transform: `scaleX(${Math.max(percent, use.tokens > 0 ? 1 : 0) / 100})` }}
          />
        </div>
        <p className="flex items-baseline justify-between gap-2 text-xs tabular-nums">
          <span>
            <span className="font-mono">{tokenLabel(use.tokens)}</span>
            <span className="text-muted-foreground"> of {tokenLabel(limit)} tokens</span>
          </span>
          <span className={cn("font-mono", full ? "text-destructive" : "text-muted-foreground")}>{percent}%</span>
        </p>
        <p className="text-xs text-pretty text-muted-foreground">
          {full
            ? "Nearly full: older messages get summarized soon, or press Compact now."
            : use.estimated
              ? "Estimated until the agent's next reply reports the exact count."
              : "As counted on the agent's last reply."}
        </p>
      </div>
    );
  }

  return (
    <section className="border-b px-4 py-3">
      <h3 className="mb-2 font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">Context window</h3>
      {body}
    </section>
  );
}

// A titled block with its count; the empty line says what will show there.
function Section({
  title,
  count,
  note,
  empty,
  children,
}: {
  title: string;
  count: number;
  note?: string;
  empty: string;
  children: ReactNode;
}) {
  return (
    <section className="border-b py-2 last:border-b-0">
      <h3 className="flex items-baseline gap-1.5 px-4 pb-1 font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
        {title}
        <span className="text-foreground tabular-nums">{count}</span>
        {note && <span className="ml-auto normal-case tracking-normal tabular-nums">{note}</span>}
      </h3>
      {count === 0 ? (
        <p className="px-4 py-1 text-xs text-pretty text-muted-foreground">{empty}</p>
      ) : (
        <ul className="flex flex-col">{children}</ul>
      )}
    </section>
  );
}

// A clickable row: an icon, a mono name that truncates from the left so a path's file name stays visible, and its meta.
function Row({
  label,
  onClick,
  icon,
  name,
  meta,
  strong = false,
}: {
  label: string;
  onClick: () => void;
  icon: ReactNode;
  name: string;
  meta: string;
  strong?: boolean;
}) {
  return (
    <li>
      <button
        type="button"
        aria-label={label}
        title={name}
        onClick={onClick}
        className="group flex w-full items-center gap-2 px-4 py-1 text-left text-xs transition-colors duration-150 hover:bg-accent focus-visible:bg-accent focus-visible:outline-none"
      >
        <span className="shrink-0">{icon}</span>
        <span className={cn("min-w-0 truncate font-mono [direction:rtl]", strong && "text-link")}>
          {/* The LRM keeps a leading `.` or `/` from jumping to the end under rtl. */}
          &lrm;{name}
        </span>
        <span className="ml-auto shrink-0 text-muted-foreground">{meta}</span>
        <ChevronRight className="size-3 shrink-0 text-muted-foreground opacity-0 transition-opacity duration-150 group-hover:opacity-100 group-focus-visible:opacity-100" />
      </button>
    </li>
  );
}
