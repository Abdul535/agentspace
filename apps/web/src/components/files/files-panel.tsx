"use client";

import { useIsFetching, useQueryClient } from "@tanstack/react-query";
import { ChevronRight, Folder, FolderOpen, RotateCw } from "lucide-react";
import { useState } from "react";

import { ChangesList, DiffView, type PickedChange, changeCount } from "@/components/files/file-changes";
import { FileViewer } from "@/components/files/file-viewer";
import { AwayState, ErrorRetry, FileIcon } from "@/components/files/workspace-states";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { TurnSnapshot } from "@/lib/api/client";
import { FileGoneError, type WorkspaceEntry, filesKeys, refreshFiles, useFolder } from "@/lib/api/files";
import { queryKeys } from "@/lib/api/queries";
import type { ShownMessage } from "@/lib/api/transcript";
import { cn } from "@/lib/utils";
import { ResizableAside } from "@/components/resizable-aside";

// Each tree level indents by this much, so nesting reads at a glance in a narrow panel.
const INDENT_PX = 14;

/** The right-hand panel on the session's workspace (ADR-058): All files and Changes. */
export function FilesPanel({
  sessionId,
  messages,
  snapshots,
  snapshotsLoading,
  running,
  initialFile = null,
}: {
  sessionId: string;
  /** The loaded messages, with their places: each turn names the prompt it answered when that is among them. */
  messages: ShownMessage[];
  snapshots: TurnSnapshot[];
  snapshotsLoading: boolean;
  running: boolean;
  /** A file to open straight away, e.g. one picked in the Context panel (ADR-064). */
  initialFile?: string | null;
}) {
  const queryClient = useQueryClient();
  // Open folders and the open file live here, so switching tabs or viewing a file keeps the tree as it was.
  const [expanded, setExpanded] = useState<Set<string>>(() => new Set());
  const [openFile, setOpenFile] = useState<string | null>(initialFile);
  const [picked, setPicked] = useState<PickedChange | null>(null);
  // Tabs switched with the arrow keys snap their bar over; a click slides it (DESIGN.md "Motion").
  const [viaKeys, setViaKeys] = useState(false);
  const fetching = useIsFetching({ queryKey: filesKeys.all(sessionId) }) > 0;
  const changes = changeCount(snapshots);

  function toggle(path: string) {
    setExpanded((current) => {
      const next = new Set(current);
      if (next.has(path)) next.delete(path);
      else next.add(path);
      return next;
    });
  }

  return (
    <ResizableAside panel="files" id="files-panel" aria-label="Files" className="hidden w-80 shrink-0 flex-col border-l bg-sidebar lg:flex xl:w-[22rem] min-[1700px]:w-[30rem]">
      <header className="flex h-12 shrink-0 items-center gap-2 border-b px-4">
        <h2 className="text-sm font-medium">Files</h2>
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
            <TooltipContent side="bottom">Updates as the agent writes files</TooltipContent>
          </Tooltip>
        )}
        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              variant="ghost"
              size="icon-sm"
              className="-mr-2 ml-auto"
              aria-label="Refresh files"
              disabled={fetching}
              onClick={() => {
                void refreshFiles(queryClient, sessionId);
                void queryClient.invalidateQueries({ queryKey: queryKeys.snapshots(sessionId) });
              }}
            >
              <RotateCw className={cn(fetching && "animate-spin")} />
            </Button>
          </TooltipTrigger>
          <TooltipContent side="bottom">
            {fetching ? "Refreshing…" : "Refresh: show changes from the terminal or background tasks"}
          </TooltipContent>
        </Tooltip>
      </header>
      <Tabs defaultValue="files" className="min-h-0 flex-1 gap-0">
        <TabsList
          className="group/panel-tabs h-9 w-full shrink-0 justify-start gap-0 rounded-none border-b bg-transparent p-0"
          data-input={viaKeys ? "keys" : "pointer"}
          onKeyDown={() => setViaKeys(true)}
          onPointerDown={() => setViaKeys(false)}
        >
          <PanelTab value="files" toward="right">
            All files
          </PanelTab>
          <PanelTab value="changes" toward="left">
            Changes
            {changes > 0 && (
              <span className="border border-input px-1 font-mono text-[10.5px] text-muted-foreground tabular-nums">
                {changes}
              </span>
            )}
          </PanelTab>
        </TabsList>
        <TabsContent value="files" className="flex min-h-0 flex-col data-[state=inactive]:hidden">
          {openFile ? (
            <FileViewer sessionId={sessionId} path={openFile} onBack={() => setOpenFile(null)} />
          ) : (
            <div className="min-h-0 flex-1 overflow-y-auto py-1">
              <RootFolder sessionId={sessionId} expanded={expanded} onToggle={toggle} onOpen={setOpenFile} />
            </div>
          )}
        </TabsContent>
        <TabsContent value="changes" className="flex min-h-0 flex-col data-[state=inactive]:hidden">
          {picked ? (
            <DiffView sessionId={sessionId} picked={picked} onBack={() => setPicked(null)} />
          ) : (
            <div className="min-h-0 flex-1 overflow-y-auto">
              <ChangesList snapshots={snapshots} messages={messages} loading={snapshotsLoading} onPick={setPicked} />
            </div>
          )}
        </TabsContent>
      </Tabs>
    </ResizableAside>
  );
}

// A tab in the Workshop style: square, with the yellow selection bar under the active one (DESIGN.md). Each bar
// shrinks and grows from the side `toward` the other tab, so switching reads as one bar sliding across.
function PanelTab({ value, toward, children }: { value: string; toward: "left" | "right"; children: React.ReactNode }) {
  return (
    <TabsTrigger
      value={value}
      className="group/tab relative h-full flex-none gap-1.5 rounded-none border-0 px-4 text-xs font-semibold text-muted-foreground shadow-none transition-colors duration-150 after:hidden hover:text-foreground data-[state=active]:bg-transparent data-[state=active]:text-foreground dark:data-[state=active]:border-0 dark:data-[state=active]:bg-transparent"
    >
      {children}
      <span
        aria-hidden
        className={cn(
          "absolute inset-x-0 bottom-0 h-0.5 scale-x-0 bg-primary transition-transform duration-move ease-in-out group-data-[state=active]/tab:scale-x-100 group-data-[input=keys]/panel-tabs:transition-none motion-reduce:transition-none",
          toward === "left" ? "origin-left" : "origin-right",
        )}
      />
    </TabsTrigger>
  );
}

type TreeProps = {
  sessionId: string;
  expanded: Set<string>;
  onToggle: (path: string) => void;
  onOpen: (path: string) => void;
};

/** The workspace root: asleep, empty, or its first level of entries. */
function RootFolder(props: TreeProps) {
  const query = useFolder(props.sessionId, ".");
  if (query.isPending) return <RowsSkeleton depth={0} />;
  if (query.isError) {
    return (
      <ErrorRetry
        message={`Couldn't list the files: ${query.error.message}`}
        retrying={query.isFetching}
        onRetry={() => query.refetch()}
      />
    );
  }
  if (query.data.status !== "ready") return <AwayState sessionId={props.sessionId} away={query.data} />;
  if (query.data.entries.length === 0) return <AwayState sessionId={props.sessionId} away={{ status: "empty", message: "" }} />;
  return <Entries {...props} folder={query.data} depth={0} />;
}

/** A folder's children, loaded only once the folder is opened, so `node_modules` costs nothing until asked. */
function FolderChildren({ path, depth, ...props }: TreeProps & { path: string; depth: number }) {
  const query = useFolder(props.sessionId, path);
  if (query.isPending) return <RowsSkeleton depth={depth} />;
  if (query.error instanceof FileGoneError) {
    return (
      <p className="py-1 pr-3 text-xs text-muted-foreground" style={{ paddingLeft: 12 + depth * INDENT_PX }}>
        This folder is gone. The agent may have moved or deleted it.
      </p>
    );
  }
  if (query.isError) {
    return (
      <ErrorRetry
        message={`Couldn't open this folder: ${query.error.message}`}
        retrying={query.isFetching}
        onRetry={() => query.refetch()}
      />
    );
  }
  // The sandbox fell asleep after the tree was opened: the root query shows the wake state once refetched.
  if (query.data.status !== "ready") return null;
  if (query.data.entries.length === 0) {
    return (
      <p className="py-1 pr-3 text-xs text-muted-foreground" style={{ paddingLeft: 12 + depth * INDENT_PX + 20 }}>
        This folder is empty.
      </p>
    );
  }
  return <Entries {...props} folder={query.data} depth={depth} />;
}

function Entries({
  folder,
  depth,
  ...props
}: TreeProps & { folder: { entries: WorkspaceEntry[]; total: number; truncated: boolean }; depth: number }) {
  // The entries present when this folder first loaded; anything after that was made while the panel was open.
  const [seen, setSeen] = useState<Set<string> | null>(null);
  if (seen === null) setSeen(new Set(folder.entries.map((e) => e.path)));
  return (
    <ul>
      {folder.entries.map((entry) => (
        <EntryRow key={entry.path} {...props} entry={entry} depth={depth} fresh={seen !== null && !seen.has(entry.path)} />
      ))}
      {folder.truncated && (
        <li className="py-1 pr-3 text-xs text-pretty text-muted-foreground" style={{ paddingLeft: 12 + depth * INDENT_PX + 20 }}>
          Showing the first {folder.entries.length} of {folder.total} entries.
        </li>
      )}
    </ul>
  );
}

function EntryRow({ entry, depth, fresh, ...props }: TreeProps & { entry: WorkspaceEntry; depth: number; fresh: boolean }) {
  const open = entry.kind === "dir" && props.expanded.has(entry.path);
  return (
    <li>
      <button
        type="button"
        aria-expanded={entry.kind === "dir" ? open : undefined}
        onClick={() => (entry.kind === "dir" ? props.onToggle(entry.path) : props.onOpen(entry.path))}
        className={cn(
          "flex h-7 w-full items-center gap-1.5 pr-3 text-left transition-colors duration-150 hover:bg-accent focus-visible:bg-accent focus-visible:outline-none",
          // A file the agent made while the panel was open fades in; the NEW mark says so without the motion.
          fresh && "animate-in duration-300 fade-in motion-reduce:animate-none",
        )}
        style={{ paddingLeft: 8 + depth * INDENT_PX }}
      >
        {entry.kind === "dir" ? (
          <>
            <ChevronRight
              className={cn("size-3.5 shrink-0 text-muted-foreground transition-transform duration-150", open && "rotate-90")}
              aria-hidden
            />
            {open ? (
              <FolderOpen className="size-4 shrink-0 text-muted-foreground" strokeWidth={1.75} aria-hidden />
            ) : (
              <Folder className="size-4 shrink-0 text-muted-foreground" strokeWidth={1.75} aria-hidden />
            )}
          </>
        ) : (
          <>
            <span className="w-3.5 shrink-0" aria-hidden />
            <FileIcon name={entry.name} className="size-4 shrink-0 text-muted-foreground" />
          </>
        )}
        <span className="min-w-0 flex-1 truncate text-[12.5px]">{entry.name}</span>
        {fresh && <span className="shrink-0 font-mono text-[10.5px] tracking-[0.06em] text-link uppercase">New</span>}
        {entry.heavy && <HeavyMark />}
      </button>
      {open && <FolderChildren {...props} path={entry.path} depth={depth + 1} />}
    </li>
  );
}

// A folder like node_modules: why it stays shut until clicked.
function HeavyMark() {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span className="shrink-0 border border-input px-1 font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
          Large
        </span>
      </TooltipTrigger>
      <TooltipContent side="left">Usually thousands of files: loaded only when you open it</TooltipContent>
    </Tooltip>
  );
}

function RowsSkeleton({ depth }: { depth: number }) {
  return (
    <div className="flex flex-col gap-1.5 py-1.5 pr-3" style={{ paddingLeft: 12 + depth * INDENT_PX }} aria-busy="true" aria-label="Loading">
      <Skeleton className="h-4 w-2/3" />
      <Skeleton className="h-4 w-1/2" />
      <Skeleton className="h-4 w-3/5" />
    </div>
  );
}
