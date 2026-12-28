"use client";

import { useMutation } from "@tanstack/react-query";
import { AlertCircle } from "lucide-react";
import { useSearchParams } from "next/navigation";
import { useEffect, useState } from "react";

import { AgentPicker } from "@/components/chat/agent-picker";
import { ApprovalModePicker } from "@/components/chat/approval-mode-picker";
import { Composer } from "@/components/chat/composer";
import type { MentionRules } from "@/components/chat/mention-menu";
import { ModelPicker } from "@/components/chat/model-picker";
import { ChatPlaceholder, ControlsSkeleton } from "@/components/chat/opening-chat";
import type { SettingsEditor } from "@/components/chat/settings-editor";
import { SetupChecklist } from "@/components/setup-checklist";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import type { ApprovalMode, SessionCreate, ThinkingLevel, UserMessage } from "@/lib/api/client";
import { typedPrompt } from "@/lib/api/content";
import { type SessionChange, useAgents, useDefaultAgent, useModels, useProviderKeys } from "@/lib/api/queries";
import { useStartChat } from "@/lib/api/start-chat";
import { streamPrompt } from "@/lib/api/stream";
import { type MentionPick, toMention } from "@/lib/mentions";

/** What the user picked for the chat before it exists; sent with its first message (ADR-097). */
type Draft = {
  /** The custom agent to run as; null for the default agent. */
  agentId: string | null;
  /** A model picked by hand; null runs the agent's own model. */
  model: string | null;
  thinking: ThinkingLevel;
  approvalMode: ApprovalMode;
};

/** The first message as the composer sent it, kept so a refusal can put it all back; `prompt` is how it shows. */
type FirstMessage = {
  content: string;
  images: string[];
  mentions: MentionPick[];
  settings: SessionCreate;
  prompt: UserMessage;
};

const NO_QUEUE = () => {};

// A picker's change applied to the draft. Switching the agent drops a model picked by hand, as a chat's own switch
// does: the new agent comes with its model (ADR-059 §2).
function withChange(draft: Draft, change: SessionChange): Draft {
  const next = { ...draft };
  if (change.agent_id !== undefined) {
    next.agentId = change.agent_id;
    next.model = null;
  }
  if (change.model !== undefined) next.model = change.model;
  if (change.thinking_level !== undefined) next.thinking = change.thinking_level;
  if (change.approval_mode !== undefined) next.approvalMode = change.approval_mode;
  return next;
}

// What `POST /sessions` gets: only what differs from the defaults, so the server's own defaults stay the truth.
function settingsOf(draft: Draft): SessionCreate {
  return {
    ...(draft.agentId ? { agent_id: draft.agentId } : {}),
    ...(draft.model ? { model: draft.model } : {}),
    ...(draft.thinking !== "off" ? { thinking_level: draft.thinking } : {}),
    ...(draft.approvalMode !== "ask" ? { approval_mode: draft.approvalMode } : {}),
  };
}

/** The home page's new chat, its agent taken from `?agent=` (the agents page's "New chat"); a new agent starts afresh. */
export function NewChatFromUrl() {
  const agentId = useSearchParams().get("agent");
  return <NewChat key={agentId ?? ""} initialAgentId={agentId} />;
}

/**
 * A chat that isn't made yet (ADR-097): the message box in the middle of the page, with the agent, model and approvals
 * to start it with. Nothing is saved until the first message goes: then the chat is made with these settings, the
 * message is sent, and the chat opens once the server has taken it.
 */
export function NewChat({ initialAgentId }: { initialAgentId: string | null }) {
  const startChat = useStartChat();
  const agents = useAgents();
  const defaultAgent = useDefaultAgent();
  const catalog = useModels();
  const keys = useProviderKeys();
  const [draft, setDraft] = useState<Draft>({
    agentId: initialAgentId,
    model: null,
    thinking: "off",
    approvalMode: "ask",
  });
  const [input, setInput] = useState("");
  const [images, setImages] = useState<string[]>([]);
  const [mentions, setMentions] = useState<MentionPick[]>([]);

  const start = useMutation({
    // Opens the chat once the server has queued the message.
    mutationFn: (first: FirstMessage) =>
      startChat(
        first.settings,
        (sessionId, signal) =>
          streamPrompt(sessionId, first.content, first.images, signal, first.mentions.map(toMention)),
        first.prompt,
      ),
    // Nothing was sent: what was typed comes back, ahead of anything typed since.
    onError: (_error, first) => {
      setInput((current) => [first.content, current].filter(Boolean).join("\n\n"));
      setImages((current) => (current.length > 0 ? current : first.images));
      setMentions((current) => (current.length > 0 ? current : first.mentions));
    },
  });
  // Held from the send until the chat's page replaces this one, so the message never leaves the screen in between.
  const sent = start.isPending || start.isSuccess ? start.variables : undefined;
  // Next keeps this page mounted but hidden once the chat opens (Cache Components), which runs effect cleanups: "New
  // chat" must come back to an empty box, not the message just sent.
  const { reset } = start;
  useEffect(() => reset, [reset]);

  // An agent from the URL that isn't the user's (deleted, mistyped) falls back to the default once the list says so.
  const agent = agents.data?.find((a) => a.id === draft.agentId) ?? null;
  const agentId = agents.data && !agent ? null : draft.agentId;
  const model = draft.model ?? (agentId ? agent?.model : defaultAgent.data?.model) ?? null;
  // Unknown when the agent couldn't load: the picker then stays out, and the chat runs the agent's own model.
  const modelLoading = agentId ? agents.isPending : defaultAgent.isPending;
  const tools = agent ? agent.tools : defaultAgent.data?.tools;
  // A model the catalog doesn't know (or a catalog that's down) may attach; the provider then decides.
  const canAttach = catalog.data?.models.find((m) => m.id === model)?.image_input ?? true;
  // Runs are paid with the user's own key (ADR-026): with none saved, say so before they type, not after they send.
  const modelKeys = keys.data?.filter((k) => k.purpose === "model") ?? [];
  const missingKey = modelKeys.length > 0 && modelKeys.every((k) => k.last4 === null) ? modelKeys[0].label : null;
  const mentionRules: MentionRules = {
    sessionId: null,
    agent: agent && { id: agent.id, name: agent.name, skills: agent.skills },
    handOffBlocked:
      tools && !tools.includes("subagent")
        ? `${agent ? agent.name : "The default agent"} can't start subagents, so it can't hand work to another agent.`
        : null,
  };

  // The pickers change the draft at once: there's no chat to save to yet, so nothing is ever on its way.
  const editor: SettingsEditor = {
    pending: false,
    variables: undefined,
    error: null,
    apply: (change, onDone) => {
      setDraft((current) => withChange(current, change));
      onDone?.();
    },
  };

  // The model and approval pickers under the message box; read-only once the message is on its way.
  const controls = (
    <>
      {model ? (
        <ModelPicker editor={editor} model={model} thinking={draft.thinking} running={sent !== undefined} />
      ) : modelLoading ? (
        // The agent's model comes from the server; a cue holds its place until it does.
        <ControlsSkeleton />
      ) : null}
      <ApprovalModePicker editor={editor} mode={draft.approvalMode} allowed={[]} running={sent !== undefined} />
    </>
  );

  // Sent: the page turns into the chat at once, the message at the top, while the chat is made and the message queued
  // (ADR-103). A refusal brings the box back with the message in it.
  if (sent) return <ChatPlaceholder prompt={sent.prompt} controls={controls} />;

  return (
    <div className="flex h-full flex-col items-center justify-center gap-6 overflow-y-auto p-6">
      <div className="flex w-full max-w-2xl flex-col gap-2 text-center">
        <h1 className="text-2xl font-semibold tracking-tight text-balance">What can we work on today?</h1>
        <p className="text-pretty text-muted-foreground">
          Each chat runs an agent on its own computer: it can run commands and read and write files there.
        </p>
      </div>
      <div className="w-full max-w-2xl">
        <AgentPicker editor={editor} agentId={agentId} agentName={agent?.name ?? null} running={false} />
        <Composer
          value={input}
          onChange={setInput}
          running={false}
          canAttach={canAttach}
          queued={[]}
          blockedReason={missingKey ? `Add your ${missingKey} API key first (API keys, in the sidebar).` : null}
          onSend={(content, sentImages, picks) =>
            start.mutate({
              content,
              images: sentImages,
              mentions: picks,
              settings: settingsOf({ ...draft, agentId }),
              prompt: typedPrompt(content, sentImages),
            })
          }
          onQueue={NO_QUEUE}
          onStop={NO_QUEUE}
          images={images}
          onImagesChange={setImages}
          mentions={mentions}
          onMentionsChange={setMentions}
          mentionRules={mentionRules}
          controls={controls}
        />
        {start.isError && (
          <Alert variant="destructive" className="mt-3">
            <AlertCircle />
            <AlertTitle>Couldn&apos;t start the chat</AlertTitle>
            <AlertDescription>
              <span className="block">{start.error.message}</span>
              <span className="block">Your message is back in the box: send it again when you&apos;re ready.</span>
            </AlertDescription>
          </Alert>
        )}
      </div>
      <SetupChecklist />
    </div>
  );
}
