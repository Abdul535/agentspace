"use client";

import {
  AlertCircle,
  ArrowDown,
  ArrowLeft,
  FolderTree,
  FoldVertical,
  Gauge,
  KeyRound,
  ListChecks,
  Loader2,
  PanelRightClose,
  PanelRightOpen,
  RotateCw,
  Square,
  SquareTerminal,
} from "lucide-react";
import dynamic from "next/dynamic";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { type ReactNode, useEffect, useState } from "react";

import { ActivityPanel } from "@/components/chat/activity-panel";
import { AgentDeletedFooter, AgentLabel, AgentPicker } from "@/components/chat/agent-picker";
import { ApprovalModePicker } from "@/components/chat/approval-mode-picker";
import {
  BranchDivider,
  BranchLinks,
  BranchOrigin,
  EditAndResend,
  MessageActions,
  branchBlocked,
} from "@/components/chat/branching";
import { Composer } from "@/components/chat/composer";
import { ContextFilesNote } from "@/components/chat/context-files-note";
import { LoadedPart, TranscriptTop } from "@/components/chat/earlier-messages";
import { ContextPanel, windowSummary } from "@/components/chat/context-panel";
import type { MentionRules } from "@/components/chat/mention-menu";
import { modelNameFor } from "@/components/chat/model-list";
import { ExportSession } from "@/components/chat/export-session";
import { MessageList } from "@/components/chat/message-list";
import { ModelPicker } from "@/components/chat/model-picker";
import { ControlsSkeleton } from "@/components/chat/opening-chat";
import { useSessionSettings } from "@/components/chat/settings-editor";
import { RateLimitCue } from "@/components/chat/rate-limit-cue";
import { RetryCue } from "@/components/chat/retry-cue";
import { NO_USAGE, SessionCost } from "@/components/chat/session-cost";
import { TaskPanel } from "@/components/chat/task-panel";
import { TodoPanel } from "@/components/chat/todo-panel";
import { TurnUndo, undoPlacement } from "@/components/chat/turn-undo";
import { FilesPanel } from "@/components/files/files-panel";
import { ContinueNote, MemberFooter, TooFewNote, WhoAnswers } from "@/components/groups/group-notes";
import { LiveTurn } from "@/components/groups/member-turn";
import { Members } from "@/components/groups/members";
import { SpeakingStrip } from "@/components/groups/speaking-strip";
import { LoadError } from "@/components/load-error";
import { TerminalPanelLoading } from "@/components/terminal/terminal-loading";
import { PlaybookProgressStrip } from "@/components/playbooks/playbook-progress";
import { PreviewList } from "@/components/preview/preview-list";
import { PreviewPane } from "@/components/preview/preview-pane";
import { RunPlaybookDialog } from "@/components/playbooks/run-dialog";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { chatOpened } from "@/lib/api/start-chat";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { BranchPublic, GroupMember, ImageInput } from "@/lib/api/client";
import type { PreviewApp } from "@/lib/api/previews";
import { imagesOf, resendable, textOf } from "@/lib/api/content";
import {
  useAgents,
  useCreateBranch,
  useModels,
  useProviderKeys,
  useSession,
  useTurnSnapshots,
} from "@/lib/api/queries";
import { shownMessages, useTranscript } from "@/lib/api/transcript";
import { useAgentRun } from "@/lib/api/use-agent-run";
import { MIN_MEMBERS, nameList, openPause, pauseText } from "@/lib/groups";
import { type MentionPick, pickLabel, toMention } from "@/lib/mentions";
import { playbookProgress } from "@/lib/playbooks";
import { useStickToBottom } from "@/lib/use-stick-to-bottom";
import { cn } from "@/lib/utils";


// xterm.js touches the browser on import, so the panel never renders on the server; it also downloads only when
// someone first opens a terminal.
const TerminalPanel = dynamic(() => import("@/components/terminal/terminal-panel").then((m) => m.TerminalPanel), {
  ssr: false,
  loading: () => <TerminalPanelLoading />,
});

// One chat's page: its header and panel toggles, the transcript, the notes above the message box, and the box itself.
export function Chat({ sessionId }: { sessionId: string }) {
  const session = useSession(sessionId);
  // The transcript, its newest page first and older ones as the reader scrolls up (ADR-077). A chat just started from
  // the home page has its first prompt in it already (ADR-103).
  const transcript = useTranscript(sessionId);
  // Drawn: the page's placeholder no longer needs the prompt of the chat being opened.
  useEffect(chatOpened, []);
  const [input, setInput] = useState("");
  // The `@` picks and images going with the next prompt (ADR-064, ADR-015); here, so a refused send can put them back
  // with the text.
  const [mentions, setMentions] = useState<MentionPick[]>([]);
  const [images, setImages] = useState<string[]>([]);
  // Attaches to a run going once the newest page is in, so the run's snapshot carries only what came after it.
  // Queued messages the run never reached go back into the input, ahead of anything typed since.
  const run = useAgentRun(sessionId, (session.data?.running ?? false) && transcript.data !== undefined, (texts) =>
    setInput((current) => [...texts, current].filter(Boolean).join("\n\n")),
  );
  // The loaded transcript, then what the live run has that it doesn't yet, then the prompt just sent (so sending never
  // leaves the chat blank), each with its place in the transcript.
  const shown = shownMessages(transcript.data ?? [], run);
  const messages = shown.map((entry) => entry.message);
  const oldest = shown[0]?.seq ?? null;
  // How many messages the chat holds, loaded or not.
  const length = Math.max(session.data?.length ?? 0, (shown.at(-1)?.seq ?? -1) + 1);
  // The to-do list and playbook read the latest of their messages wherever they are: those older than the loaded part
  // come with the chat (ADR-077).
  const anchored = [
    ...(session.data?.anchors ?? []).filter((entry) => oldest === null || entry.seq < oldest).map((entry) => entry.message),
    ...messages,
  ];
  // Each turn that wrote files gets an undo control under it (ADR-050); `undoTarget` is the one being undone.
  const snapshots = useTurnSnapshots(sessionId);
  const [undoTarget, setUndoTarget] = useState<string | null>(null);
  const undoControls = new Map(
    [...undoPlacement(snapshots.data ?? [], shown)].map(([index, snapshot]) => [
      index,
      <TurnUndo
        key={snapshot.id}
        snapshot={snapshot}
        // The server's word too: a run another tab or server drives may not be streaming to this one.
        running={run.running || (session.data?.running ?? false)}
        undoing={run.undoing && undoTarget === snapshot.id}
        onUndo={() => {
          setUndoTarget(snapshot.id);
          run.undo(snapshot.id);
        }}
      />,
    ]),
  );
  // The right-hand panel: Context (ADR-064), Activity, Files (ADR-058), Terminal (ADR-062) or an app's Preview
  // (ADR-061), one at a time; closed by default so the chat gets the width.
  const [sidePanel, setSidePanel] = useState<"context" | "activity" | "files" | "terminal" | "preview" | null>(null);
  // A file the Context panel asked the Files panel to open; the panel remounts on it.
  const [filesFocus, setFilesFocus] = useState<string | null>(null);
  const contextOpen = sidePanel === "context";
  const [previewApp, setPreviewApp] = useState<PreviewApp | null>(null);
  const previewOpen = sidePanel === "preview" && previewApp !== null;
  const activityOpen = sidePanel === "activity";
  const filesOpen = sidePanel === "files";
  const terminalOpen = sidePanel === "terminal";
  // Once opened, the terminal stays mounted while another panel shows, so its shell and screen live on.
  const [terminalUsed, setTerminalUsed] = useState(false);
  // The pickers on the message box save to this chat, each with its own change on its way.
  const agentSettings = useSessionSettings(sessionId);
  const modelSettings = useSessionSettings(sessionId);
  const approvalSettings = useSessionSettings(sessionId);
  const catalog = useModels();
  const contextLimit = catalog.data?.models.find((m) => m.id === session.data?.model)?.context_length;
  // What `@` may offer in this chat: its agent's skills, and whether it can hand work to another agent (ADR-064).
  const agents = useAgents(Boolean(session.data?.agent_id));
  const chatAgent = agents.data?.find((a) => a.id === session.data?.agent_id) ?? null;
  // A group of agents taking turns, or one member's own side of it (ADR-110).
  const isGroup = session.data?.kind === "group";
  const isMember = session.data?.kind === "member";
  const members = session.data?.members ?? [];
  const mentionRules: MentionRules | null = session.data
    ? {
        sessionId,
        members: isGroup ? members : undefined,
        agent: chatAgent && { id: chatAgent.id, name: chatAgent.name, skills: chatAgent.skills },
        handOffBlocked: !(chatAgent ? chatAgent.tools : session.data.tools).includes("subagent")
          ? `${chatAgent ? chatAgent.name : "This chat"} can't start subagents, so it can't hand work to another agent.`
          : null,
      }
    : null;
  // A model the catalog doesn't know (or a catalog that's down) may attach; the provider then decides.
  const canAttach = catalog.data?.models.find((m) => m.id === session.data?.model)?.image_input ?? true;
  // Runs are paid with the user's own key (ADR-026): with none saved, say so before they type, not after they send.
  const keys = useProviderKeys();
  const providerKey = keys.data?.find((k) => k.provider === session.data?.provider);
  const missingKey = providerKey && providerKey.last4 === null ? providerKey.label : null;
  // Without a Daytona key the chat still answers, but has no computer (ADR-072): a note, not a block.
  const missingSandbox = keys.data?.find((k) => k.purpose === "sandbox" && k.last4 === null)?.label ?? null;
  // "Add key" opens the keys page, which offers a link back to this chat once the key is saved.
  const keysHref = `/keys?next=/sessions/${encodeURIComponent(sessionId)}`;
  // A subagent's chat (ADR-052): watched, answered and stopped here, but only its parent's call runs it.
  const parentId = session.data?.parent_session_id ?? null;
  // The chat's playbook (ADR-057), read from the transcript; its strip offers Resume when it stopped short.
  const busy = run.running || (session.data?.running ?? false);
  // Its agent was deleted (ADR-059 §2): readable, but the server refuses to run it.
  const agentDeleted = session.data?.agent_deleted ?? false;
  const progress = playbookProgress(anchored, busy);
  const [runningPlaybook, setRunningPlaybook] = useState(false);
  // Why the group's agents can't come or go now, and why it can't be written to; the server refuses both too.
  const [membersOpen, setMembersOpen] = useState(false);
  const tooFew = isGroup && members.filter((member) => member.can_speak).length < MIN_MEMBERS;
  const membersBlock = busy ? "Wait for the agents to finish, or stop them, before you add or remove one." : null;
  const groupBlock = tooFew ? `A group needs at least ${MIN_MEMBERS} agents to talk. Add one first.` : null;
  const keyBlock = missingKey ? `Add your ${missingKey} API key first (API keys, in the sidebar).` : null;
  const playbookBlock = keyBlock ?? (busy ? "Wait for the agent to finish, or stop it first." : null);

  // Branching (ADR-054): which message is being branched from or edited, and where a branch's own messages start.
  // Messages are named by their place in the transcript, which stays the same however much of it is loaded.
  const router = useRouter();
  const makeBranch = useCreateBranch(sessionId);
  const [branchingAt, setBranchingAt] = useState<number | null>(null);
  const [editing, setEditing] = useState<number | null>(null);
  const branchedAt = session.data?.branched_at ?? null;
  const sourceId = session.data?.branched_from_session_id ?? null;
  const sourceTitle = session.data?.branched_from_title ?? null;
  const branchError = (seq: number) => (makeBranch.isError && branchingAt === seq ? makeBranch.error.message : null);
  const blocked = branchBlocked(run.running || (session.data?.running ?? false), makeBranch.isPending);

  function branchFrom(seq: number, prompt?: { content: string; images: ImageInput[] }) {
    setBranchingAt(seq);
    // Branching from message i keeps it; resending an edit of prompt i keeps only what came before it.
    const keep = prompt ? seq : seq + 1;
    makeBranch.mutate(
      { keep, prompt },
      {
        onSuccess: (branch) => {
          setEditing(null);
          if (branch) router.push(`/sessions/${branch.id}`);
        },
      },
    );
  }

  // The branch's first run copies its files before anything else; its notice (copied, or why not) ends the wait.
  const copyingFiles =
    run.running &&
    !run.waitingForWorker &&
    branchedAt !== null &&
    (session.data?.branch_has_files ?? false) &&
    !shown.some((entry) => entry.seq >= branchedAt && entry.message.role === "notice");

  // Between a send (or a finished step) and the next words nothing streams: say the agent is on it.
  // Left out when something else on screen already says what the run is doing or waiting for.
  const working =
    run.running &&
    // A group says who speaks in its own strip and card.
    !isGroup &&
    !run.draft &&
    !run.draftThinking &&
    run.pendingTools.size === 0 &&
    run.approval === null &&
    run.retry === null &&
    !run.compacting &&
    !run.workspaceStarting &&
    !run.reconnecting &&
    !run.undoing &&
    !copyingFiles;

  // After a message: its turn's undo, "Branched here" on a branch, and links to the branches made from it. Each shows
  // once its message is loaded.
  const afterMessage = new Map<number, ReactNode>(undoControls);
  function addAfter(seq: number, node: ReactNode) {
    afterMessage.set(seq, [afterMessage.get(seq), node]);
  }
  if (branchedAt !== null && branchedAt > 0 && branchedAt <= length) {
    addAfter(branchedAt - 1, <BranchDivider key="branched-here" sourceId={sourceId} sourceTitle={sourceTitle} />);
  }
  const branchesAt = new Map<number, BranchPublic[]>();
  for (const b of session.data?.branches ?? []) branchesAt.set(b.at, [...(branchesAt.get(b.at) ?? []), b]);
  for (const [at, branches] of branchesAt) {
    if (at > 0 && at <= length) addAfter(at - 1, <BranchLinks key={`branches-${at}`} branches={branches} />);
  }

  // "Edit and resend": the prompt being edited shows as an editor in its place. Its images go again as they are: a
  // stored one by its id, so the branch doesn't upload it twice (ADR-077).
  const replaced = new Map<number, ReactNode>();
  const original = editing !== null ? shown.find((entry) => entry.seq === editing)?.message : undefined;
  if (editing !== null && original?.role === "user") {
    const images = imagesOf(original.content).map(resendable);
    replaced.set(
      editing,
      <EditAndResend
        key={`edit-${editing}`}
        initial={textOf(original.content)}
        hasImages={images.length > 0}
        busy={makeBranch.isPending && branchingAt === editing}
        blocked={(missingKey ? `Add your ${missingKey} API key first (API keys, in the sidebar).` : null) ?? blocked}
        error={branchError(editing)}
        onSend={(text) => branchFrom(editing, { content: text, images })}
        onCancel={() => setEditing(null)}
      />,
    );
  }
  const actionsFor = (seq: number, role: "user" | "assistant", compact = false) => (
    <MessageActions
      compact={compact}
      align={role === "user" ? "end" : "start"}
      blocked={blocked}
      busy={makeBranch.isPending && branchingAt === seq && editing === null}
      error={editing === null ? branchError(seq) : null}
      onBranch={() => branchFrom(seq)}
      onEdit={
        role === "user"
          ? () => {
              makeBranch.reset();
              setEditing(seq);
            }
          : undefined
      }
    />
  );

  // Keep the newest output in view while it streams, unless the reader scrolled up; then offer a way back down. When
  // older messages load above, the reader's place stays put.
  const { scrollerRef, contentRef, atBottom, jumpToLatest } = useStickToBottom();
  // The tab names the chat once it has loaded, and a question waiting in a background tab says so first (ADR-039).
  // Rendered as a <title> (React 19 hoists it into the head), so a rename mid-question can't leave a stale title.
  const waiting = run.approval !== null;
  const tabTitle = session.data
    ? `${waiting ? "Waiting for you · " : ""}${session.data.title ?? "Untitled chat"} · agentspace`
    : null;

  // Only when there's nothing to show: a background refetch that fails keeps the chat on screen.
  if (session.isError && !session.data) {
    return (
      <div className="p-6">
        <LoadError
          what="this chat"
          error={session.error}
          onRetry={() => void session.refetch()}
          retrying={session.isFetching}
        />
      </div>
    );
  }

  // The context window's fill, said on the Context button's tooltip so it is one hover away (ADR-064). The newest page
  // holds the latest reply, whose usage it starts from.
  const windowNote = windowSummary(messages, contextLimit);
  // The server sums the cost of replies through `usage.through`; those shown after it are added. An API older than
  // ADR-077 sends no usage: then every reply after the copied ones is summed here.
  const usage = session.data?.usage ?? { ...NO_USAGE, through: branchedAt ?? 0 };
  const costAfter = shown.filter((entry) => entry.saved && entry.seq >= usage.through).map((entry) => entry.message);
  // Where a group waits at a pause, for the note that offers Continue.
  const pauseAt = isGroup ? openPause(shown) : null;
  const pauseMessage = pauseAt !== null ? shown[pauseAt].message : null;
  // Side panels read the loaded messages; while older ones aren't, they say how much of the chat that is.
  const loadedPart = <LoadedPart transcript={transcript} total={length} />;
  // With a side panel open the header is short of room, so its buttons drop their labels below 1800px.
  const labelClass = sidePanel !== null ? "sr-only min-[1800px]:not-sr-only" : undefined;

  return (
    <div className="flex h-full">
      {tabTitle && <title>{tabTitle}</title>}
      <div className="flex min-w-0 flex-1 flex-col">
        <header className="flex h-12 shrink-0 items-center gap-3 border-b px-6">
          {session.data ? (
            <>
              {parentId && (
                <>
                  <Button variant="ghost" size="sm" className="-ml-2 shrink-0" asChild>
                    <Link href={`/sessions/${parentId}`}>
                      <ArrowLeft />
                      {isMember ? "Group chat" : "Parent chat"}
                    </Link>
                  </Button>
                  <span className="shrink-0 border border-input px-1.5 py-0.5 font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
                    {isMember ? "Group member" : "Subagent"}
                  </span>
                </>
              )}
              <h1 className="min-w-0 truncate text-sm font-medium">{session.data.title ?? "Untitled chat"}</h1>
              {/* Beside a side panel below xl the header is short of room: the panel toggles must stay in reach. */}
              {isGroup ? (
                <Members
                  groupId={sessionId}
                  members={members}
                  blocked={membersBlock}
                  open={membersOpen}
                  onOpenChange={setMembersOpen}
                />
              ) : (
                <span className={cn("contents", sidePanel !== null && "max-xl:hidden")}>
                  <AgentLabel name={session.data.agent_name ?? null} deleted={session.data.agent_deleted ?? false} />
                </span>
              )}
              {/* A subagent never runs again, so its model only says what it ran with; a chat's is on the message box. */}
              {parentId && (
                <span className="truncate text-xs text-muted-foreground">
                  {modelNameFor(session.data.model, catalog.data?.models)}
                </span>
              )}
              {/* Pushes cost and the actions to the right, which the model picker used to do. */}
              <div className="flex-1" />
              <span className={cn("contents", sidePanel !== null && "max-xl:hidden")}>
                <SessionCost usage={usage} after={costAfter} />
              </span>
            </>
          ) : (
            <Skeleton className="mr-auto h-4 w-48" />
          )}
          {/* The actions never shrink, so a long title truncates instead of pushing them out of view. */}
          <div className="flex shrink-0 items-center gap-1">
            {session.data && (
              <ExportSession
                sessionId={sessionId}
                empty={length === 0}
                running={run.running}
                iconOnly={sidePanel !== null}
              />
            )}
            {/* A group has no playbooks, no context of its own to compact, and no window to show (ADR-110 §6). */}
            {session.data && !parentId && !isGroup && (
              <Tooltip>
                {/* A span keeps the tooltip working: a disabled button gets no hover events. */}
                <TooltipTrigger asChild>
                  <span tabIndex={playbookBlock ? 0 : undefined}>
                    <Button
                      variant="ghost"
                      size="sm"
                      disabled={playbookBlock !== null}
                      onClick={() => setRunningPlaybook(true)}
                    >
                      <ListChecks />
                      <span className={labelClass}>Playbook</span>
                    </Button>
                  </span>
                </TooltipTrigger>
                <TooltipContent side="bottom">{playbookBlock ?? "Run one of your saved playbooks in this chat"}</TooltipContent>
              </Tooltip>
            )}
            {session.data && !parentId && !isGroup && (
              <Tooltip>
                <TooltipTrigger asChild>
                  <span tabIndex={run.running ? 0 : undefined}>
                    <Button variant="ghost" size="sm" disabled={run.running} onClick={run.compact}>
                      <FoldVertical />
                      <span className={labelClass}>Compact</span>
                    </Button>
                  </span>
                </TooltipTrigger>
                <TooltipContent side="bottom">
                  {run.running
                    ? "Wait for the agent to finish, then compact"
                    : "Summarize older messages so the model reads less"}
                </TooltipContent>
              </Tooltip>
            )}
            {/* Hidden below lg, where the panels themselves are hidden. */}
            {session.data && !isGroup && (
              <Tooltip>
                <TooltipTrigger asChild>
                  <Button
                    variant="ghost"
                    size="icon"
                    className={cn("hidden lg:inline-flex", contextOpen && "bg-accent")}
                    aria-label={contextOpen ? "Hide context" : "Show context"}
                    aria-expanded={contextOpen}
                    aria-controls="context-panel"
                    onClick={() => setSidePanel((open) => (open === "context" ? null : "context"))}
                  >
                    <Gauge />
                  </Button>
                </TooltipTrigger>
                <TooltipContent side="bottom">
                  {contextOpen
                    ? "Hide this chat's context"
                    : `Outputs, files, tools and skills${windowNote ? ` · ${windowNote}` : ""}`}
                </TooltipContent>
              </Tooltip>
            )}
            <Tooltip>
              <TooltipTrigger asChild>
                <Button
                  variant="ghost"
                  size="icon"
                  className={cn("hidden lg:inline-flex", filesOpen && "bg-accent")}
                  aria-label={filesOpen ? "Hide files" : "Show files"}
                  aria-expanded={filesOpen}
                  aria-controls="files-panel"
                  onClick={() => {
                    setFilesFocus(null);
                    setSidePanel((open) => (open === "files" ? null : "files"));
                  }}
                >
                  <FolderTree />
                </Button>
              </TooltipTrigger>
              <TooltipContent side="bottom">
                {filesOpen ? "Hide this chat's files" : "See the files on this chat's computer, and what each turn changed"}
              </TooltipContent>
            </Tooltip>
            {session.data && (
              <Tooltip>
                <TooltipTrigger asChild>
                  <Button
                    variant="ghost"
                    size="icon"
                    className={cn("hidden lg:inline-flex", terminalOpen && "bg-accent")}
                    aria-label={terminalOpen ? "Hide terminal" : "Show terminal"}
                    aria-expanded={terminalOpen}
                    aria-controls="terminal-panel"
                    onClick={() => {
                      setTerminalUsed(true);
                      setSidePanel((open) => (open === "terminal" ? null : "terminal"));
                    }}
                  >
                    <SquareTerminal />
                  </Button>
                </TooltipTrigger>
                <TooltipContent side="bottom">
                  {terminalOpen ? "Hide the terminal (its shell keeps running)" : "Open a shell on this chat's computer"}
                </TooltipContent>
              </Tooltip>
            )}
            <Tooltip>
              <TooltipTrigger asChild>
                <Button
                  variant="ghost"
                  size="icon"
                  className="-mr-2 hidden lg:inline-flex"
                  aria-label={activityOpen ? "Hide activity" : "Show activity"}
                  aria-expanded={activityOpen}
                  aria-controls="activity-panel"
                  onClick={() => setSidePanel((open) => (open === "activity" ? null : "activity"))}
                >
                  {activityOpen ? <PanelRightClose /> : <PanelRightOpen />}
                </Button>
              </TooltipTrigger>
              <TooltipContent side="bottom">
                {activityOpen ? "Hide this chat's activity" : "Show activity: every message and tool call, in order"}
              </TooltipContent>
            </Tooltip>
          </div>
        </header>

        {session.data && branchedAt !== null && (
          <BranchOrigin sourceId={sourceId} sourceTitle={sourceTitle} at={branchedAt} />
        )}
        <div className="relative flex min-h-0 flex-1 flex-col">
          <div ref={scrollerRef} className="min-h-0 flex-1 overflow-y-auto [overflow-anchor:none]">
            <div ref={contentRef} className="mx-auto w-full max-w-3xl px-6 py-8">
              {transcript.isError && !transcript.data ? (
                // The chat loaded but its messages didn't: say so where they'd be, with a way to try again.
                <LoadError
                  what="this chat's messages"
                  error={transcript.error}
                  onRetry={() => void transcript.refetch()}
                  retrying={transcript.isFetching}
                />
              ) : transcript.isPending ? (
                // Not the chat's details too: a new chat's first prompt shows while they load (ADR-103).
                <div className="flex flex-col gap-4">
                  <Skeleton className="h-10 w-1/2 self-end" />
                  <Skeleton className="h-20 w-full" />
                </div>
              ) : shown.length === 0 && !run.running ? (
                <EmptyChat
                  members={isGroup ? members : null}
                  memberName={isMember ? (session.data?.title ?? "This agent") : null}
                  noComputer={missingSandbox !== null}
                />
              ) : (
                <>
                  <TranscriptTop transcript={transcript} />
                  <MessageList
                    entries={shown}
                    draft={run.draft}
                    draftThinking={run.draftThinking}
                    pendingTools={run.pendingTools}
                    toolOutput={run.toolOutput}
                    toolDetails={run.toolDetails}
                    running={run.running}
                    working={working}
                    approvals={{ open: run.approval, outcomes: run.approvalOutcomes, answer: run.answer }}
                    afterMessage={afterMessage}
                    // A group can't be branched or its messages edited yet (ADR-110 §6).
                    actionsFor={parentId || isGroup ? undefined : actionsFor}
                    replaced={replaced}
                    given={isMember ? (session.data?.title ?? "This agent") : undefined}
                    live={
                      run.speaking && (
                        // One card per turn, so each starts empty.
                        <LiveTurn key={`${run.speaking.member_id}-${run.speaking.round}`} turn={run.speaking} />
                      )
                    }
                  />
                </>
              )}
            </div>
          </div>
          {/* Once the reader scrolls up, new output stops pulling them down; this brings them back to it. */}
          {!atBottom && (
            <Button
              size="sm"
              variant="outline"
              onClick={jumpToLatest}
              className="absolute bottom-3 left-1/2 -translate-x-1/2 animate-in bg-card shadow-sm duration-150 ease-out fade-in slide-in-from-bottom-1"
            >
              <ArrowDown />
              Jump to latest
            </Button>
          )}
        </div>

        <div className="mx-auto w-full max-w-3xl px-6 pb-6">
          {run.error && (
            <Alert variant="destructive" className="mb-3">
              <AlertCircle />
              {/* Neutral: a prompt, Continue, Compact or a compaction after a run can each land here. */}
              <AlertTitle>Something went wrong</AlertTitle>
              <AlertDescription>
                {run.error}
                {/* The stream gave up, not the run: it may still be going on the server, so offer to watch it again. */}
                {run.lostConnection && (
                  <div className="mt-2">
                    <Button size="sm" variant="outline" onClick={run.reattach}>
                      <RotateCw />
                      Reconnect
                    </Button>
                  </div>
                )}
              </AlertDescription>
            </Alert>
          )}
          {run.limitedUntil !== null && <RateLimitCue until={run.limitedUntil} />}
          {run.reconnecting && (
            <p role="status" className="mb-3 flex items-center gap-2 text-sm text-muted-foreground">
              <Loader2 className="size-4 animate-spin" />
              Connection lost. Reconnecting…
            </p>
          )}
          {/* Faded in late: a run a worker took at once still looks queued while it connects to its MCP servers. */}
          {run.waitingForWorker && !isGroup && (
            <p
              role="status"
              className="mb-3 flex animate-in items-center gap-2 text-sm text-pretty text-muted-foreground fade-in fill-mode-backwards delay-3000"
            >
              <Loader2 className="size-4 shrink-0 animate-spin" />
              Waiting in line… Your message is saved; the reply starts when it&apos;s your turn. Stop cancels it.
            </p>
          )}
          {run.workspaceStarting && (
            <p role="status" className="mb-3 flex items-center gap-2 text-sm text-pretty text-muted-foreground">
              <Loader2 className="size-4 shrink-0 animate-spin" />
              Starting this chat&apos;s computer… usually a few seconds. Your files are kept.
            </p>
          )}
          {copyingFiles && (
            <p role="status" className="mb-3 flex items-center gap-2 text-sm text-pretty text-muted-foreground">
              <Loader2 className="size-4 shrink-0 animate-spin" />
              Copying the files from the chat this branched from…
            </p>
          )}
          {run.running && <ContextFilesNote files={run.contextFiles} />}
          {run.retry && <RetryCue retry={run.retry} />}
          {run.compacting && (
            <p role="status" className="mb-3 flex items-center gap-2 text-sm text-muted-foreground">
              <Loader2 className="size-4 animate-spin" />
              Compacting older messages…
            </p>
          )}
          {/* The last run stopped (error, Stop, server restart) before the agent replied: offer to pick it up. */}
          {!busy && isGroup && session.data?.can_continue && !groupBlock && !missingKey && (
            <ContinueNote
              pause={pauseMessage?.role === "group_event" ? pauseMessage : null}
              text={pauseAt !== null ? pauseText(shown, pauseAt) : ""}
              onContinue={run.resume}
            />
          )}
          {tooFew && !busy && <TooFewNote members={members} onAdd={() => setMembersOpen(true)} />}
          {!run.running && !parentId && !isGroup && session.data?.can_continue && !progress?.resumable && (
            <div className="mb-3 flex items-center justify-between gap-3 rounded-lg border px-3 py-2 text-sm">
              <span className="text-muted-foreground">The agent stopped before it finished replying.</span>
              <Button size="sm" variant="outline" onClick={run.resume}>
                <RotateCw />
                Continue
              </Button>
            </div>
          )}
          {missingKey && (
            <div className="mb-3 flex items-center justify-between gap-3 border px-3 py-2 text-sm">
              <span className="flex items-center gap-2 text-pretty text-muted-foreground">
                <KeyRound className="size-4 shrink-0" />
                Add your {missingKey} API key to start. Runs are billed to your own {missingKey} account.
              </span>
              <Button size="sm" asChild>
                <Link href={keysHref}>Add key</Link>
              </Button>
            </div>
          )}
          {/* One ask at a time: the model key comes first, since nothing runs without it. */}
          {missingSandbox && !missingKey && !parentId && (
            <div className="mb-3 flex items-center justify-between gap-3 border px-3 py-2 text-sm">
              <span className="flex items-center gap-2 text-pretty text-muted-foreground">
                <KeyRound className="size-4 shrink-0" />
                You can chat now. To let the agent run commands and use files, add your {missingSandbox} API key.
              </span>
              <Button size="sm" variant="outline" asChild>
                <Link href={keysHref}>Add key</Link>
              </Button>
            </div>
          )}
          {progress && !parentId && (
            <PlaybookProgressStrip progress={progress} blockedReason={keyBlock} onResume={run.resumePlaybook} />
          )}
          <TodoPanel messages={anchored} running={run.running} />
          {!parentId && <TaskPanel sessionId={sessionId} />}
          {!parentId && (
            <PreviewList
              sessionId={sessionId}
              busy={busy}
              openPort={previewOpen ? previewApp.port : null}
              onOpen={(app) => {
                setPreviewApp(app);
                setSidePanel("preview");
              }}
            />
          )}
          {/* It says when the group waits in line too, so one box stays put from the first moment to the last. */}
          {isGroup && run.running && (
            <SpeakingStrip
              turn={run.speaking}
              inLine={run.waitingForWorker}
              approval={run.approval}
              onAnswer={run.answer}
            />
          )}
          {/* The agent is picked before the first message; after that the header says which one it is (ADR-059). */}
          {session.data && !parentId && !isGroup && !agentDeleted && length === 0 && !run.running && (
            <AgentPicker
              editor={agentSettings}
              agentId={session.data.agent_id ?? null}
              agentName={session.data.agent_name ?? null}
              running={busy}
            />
          )}
          {parentId && isMember ? (
            <MemberFooter groupId={parentId} name={session.data?.title ?? "this agent"} />
          ) : parentId ? (
            <SubagentFooter parentId={parentId} running={run.running} onStop={run.stop} />
          ) : agentDeleted && !run.running ? (
            <AgentDeletedFooter name={session.data?.agent_name ?? null} />
          ) : (
            <Composer
              value={input}
              blockedReason={keyBlock ?? groupBlock}
              onChange={setInput}
              running={run.running}
              stopping={run.stopping}
              canAttach={canAttach}
              queued={run.queued}
              onSend={(content, sentImages, picks) => {
                // The reader's own message is the newest thing; show it even if they had scrolled up.
                jumpToLatest();
                run.send(content, sentImages, picks.map(toMention), () => {
                  // Refused before any run started (a deleted file, a skill the agent can't use): give it all back.
                  setInput((current) => current || content);
                  setImages((current) => (current.length > 0 ? current : sentImages));
                  setMentions((current) => (current.length > 0 ? current : picks));
                });
              }}
              images={images}
              onImagesChange={setImages}
              mentions={mentions}
              onMentionsChange={setMentions}
              mentionRules={parentId ? null : mentionRules}
              onQueue={run.queue}
              onStop={run.stop}
              controls={
                session.data ? (
                  <>
                    {/* Each of a group's agents runs on its own model. */}
                    {!isGroup && (
                      <ModelPicker
                        editor={modelSettings}
                        model={session.data.model}
                        thinking={session.data.thinking_level}
                        running={run.running}
                      />
                    )}
                    <ApprovalModePicker
                      editor={approvalSettings}
                      mode={session.data.approval_mode ?? "ask"}
                      allowed={session.data.allowed_tools ?? []}
                      running={run.running}
                      group={isGroup ? { id: sessionId, members } : undefined}
                    />
                    {isGroup && !groupBlock && (
                      <WhoAnswers
                        draft={input}
                        messages={messages}
                        members={members}
                        queued={run.queued.map((message) => message.content)}
                        picked={mentions.map(pickLabel)}
                        speaking={run.speaking?.name ?? null}
                        running={run.running}
                      />
                    )}
                  </>
                ) : (
                  <ControlsSkeleton />
                )
              }
            />
          )}
        </div>
      </div>
      <RunPlaybookDialog
        open={runningPlaybook}
        onOpenChange={setRunningPlaybook}
        onRun={(playbook, inputs) => {
          setRunningPlaybook(false);
          run.runPlaybook(playbook.id, inputs);
        }}
      />
      {previewOpen && (
        <PreviewPane
          key={previewApp.port}
          sessionId={sessionId}
          app={previewApp}
          onClose={() => setSidePanel(null)}
        />
      )}
      {contextOpen && (
        <ContextPanel
          messages={messages}
          loadedPart={loadedPart}
          pendingTools={run.pendingTools}
          model={session.data?.model ?? null}
          loading={session.isPending || transcript.isPending}
          running={busy}
          onOpenFile={(path) => {
            setFilesFocus(path);
            setSidePanel("files");
          }}
        />
      )}
      {activityOpen && (
        <ActivityPanel messages={messages} draft={run.draft} pendingTools={run.pendingTools} loadedPart={loadedPart} />
      )}
      {filesOpen && (
        <FilesPanel
          key={filesFocus ?? "files"}
          initialFile={filesFocus}
          sessionId={sessionId}
          messages={shown}
          snapshots={snapshots.data ?? []}
          snapshotsLoading={snapshots.isPending}
          running={busy}
        />
      )}
      {terminalUsed && <TerminalPanel sessionId={sessionId} hidden={!terminalOpen} />}
    </div>
  );
}

// What an empty chat says: what to do here, and what will happen.
function EmptyChat({
  members,
  memberName,
  noComputer,
}: {
  /** A group's agents (ADR-110); null for any other chat. */
  members: GroupMember[] | null;
  /** Whose side of a group this chat is; null when it isn't one. */
  memberName: string | null;
  /** Without a Daytona key the chat has no computer, and the note above the message box says so. */
  noComputer: boolean;
}) {
  let text = "Ask the agent anything. In this chat it has its own computer: it can run commands, and the files it writes show in Files.";
  if (members) {
    const speakers = members.filter((member) => member.can_speak);
    // With too few to talk, the note above the message box says what to do.
    text = speakers.length < MIN_MEMBERS
      ? "This group can't talk yet."
      : `${nameList(speakers.map((member) => member.name))} are here. Everyone answers your message in turn; type @ to ask only some of them.`;
  } else if (memberName) {
    text = `${memberName} hasn't spoken in its group yet. What it reads and does before each reply shows here.`;
  } else if (noComputer) {
    text = "Ask the agent anything.";
  }
  return <p className="pt-16 text-center text-balance text-muted-foreground">{text}</p>;
}

// In place of the composer on a subagent's chat: why there is nothing to type, where to go, and Stop while it runs.
function SubagentFooter({ parentId, running, onStop }: { parentId: string; running: boolean; onStop: () => Promise<void> }) {
  const [stopping, setStopping] = useState(false);

  async function stop() {
    setStopping(true);
    try {
      await onStop();
    } finally {
      setStopping(false);
    }
  }

  return (
    <div className="flex items-center justify-between gap-3 border px-3 py-2 text-sm">
      <span className="text-pretty text-muted-foreground">
        {running
          ? "A subagent is working on a task for its parent chat. You can answer its questions here, or stop it; the parent then carries on without its answer."
          : "This subagent's task is over. Its answer went back to the parent chat; continue the conversation there."}
      </span>
      {running ? (
        <Button size="sm" variant="outline" className="shrink-0" disabled={stopping} onClick={stop}>
          {stopping ? <Loader2 className="animate-spin" /> : <Square />}
          {stopping ? "Stopping…" : "Stop"}
        </Button>
      ) : (
        <Button size="sm" variant="outline" className="shrink-0" asChild>
          <Link href={`/sessions/${parentId}`}>
            <ArrowLeft />
            Parent chat
          </Link>
        </Button>
      )}
    </div>
  );
}
