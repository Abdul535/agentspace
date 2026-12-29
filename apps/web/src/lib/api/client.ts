import createClient from "openapi-fetch";

import { authHeaders, onSessionEnded } from "@/lib/auth/browser";

import { noteRateLimit, rateLimitOf } from "./rate-limit";
import type { components, paths } from "./schema";
import { busyOf } from "./transfers";

/** Typed client for the FastAPI backend, reached through the `/api` rewrite in next.config.ts. */
export const api = createClient<paths>({ baseUrl: "/api" });

// Every call carries the signed-in user's token; a 401 means the session is over, so sign in again (ADR-024).
api.use({
  onRequest: async ({ request }) => {
    for (const [name, value] of Object.entries(await authHeaders())) request.headers.set(name, value);
    return request;
  },
  onResponse: async ({ response }) => {
    if (response.status === 401) onSessionEnded();
    // Over a rate limit (ADR-085): thrown like a network failure, so retries and polls wait it out; the notice says
    // how long.
    const refusal = await rateLimitOf(response);
    if (refusal) {
      noteRateLimit(refusal);
      throw refusal;
    }
    // A big transfer the server had no room for (ADR-086): thrown so the request waits and asks again on its own.
    const busy = await busyOf(response);
    if (busy) throw busy;
    // An error without our JSON `detail` (a proxy's 502, a crash's plain-text 500) gets words a person can act on.
    if (!response.ok && !response.headers.get("content-type")?.includes("json")) {
      return new Response(JSON.stringify({ detail: statusMessage(response.status) }), {
        status: response.status,
        statusText: response.statusText,
        headers: { "content-type": "application/json" },
      });
    }
    return response;
  },
  onError: ({ error }) => {
    // fetch itself failed (offline, the API down): say so, not "Failed to fetch". Aborts pass through untouched.
    if (error instanceof TypeError) return new Error(UNREACHABLE);
  },
});

// What a failed request says when the network, not the server, failed.
export const UNREACHABLE = "agentspace isn't reachable. Check your connection, then try again.";

/** What to tell the user about an error status the server didn't explain. */
export function statusMessage(status: number): string {
  if (status === 401) return "You were signed out. Sign in again.";
  if (status === 403) return "You don't have access to this.";
  if (status === 404) return "It's gone: it may have been deleted.";
  if (status === 408 || status === 504) return "agentspace took too long to answer. Try again.";
  if (status === 413) return "That's too big to send.";
  if (status === 429) return "Too many requests. Wait a moment, then try again.";
  if (status === 502 || status === 503) return "agentspace isn't reachable right now. Try again in a moment.";
  if (status >= 500) return "agentspace hit a problem. Try again in a moment.";
  return `Something went wrong (status ${status}). Try again.`;
}

type Schemas = components["schemas"];
// A chat as the list shows it, a page at a time, and the status polled in place of the list (ADR-076).
export type SessionListItem = Schemas["SessionListItem"];
export type SessionStatus = Schemas["SessionStatus"];
export type SessionDetail = Schemas["SessionDetail"];
/** The settings a new chat starts with; each left out takes the default (ADR-097). */
export type SessionCreate = Schemas["SessionCreate"];
/** A chat as `POST /sessions` and `PATCH` return it: its settings, without what `GET` adds. */
export type SessionPublic = Schemas["SessionPublic"];
/** What a chat's replies cost, summed by the server through `through` messages (ADR-077). */
export type SessionUsage = Schemas["SessionUsage"];
export type BranchPublic = Schemas["BranchPublic"];
// Group chats (ADR-110): who is in one, a member's turn and the group's own events in its transcript, and who speaks now.
export type GroupCreate = Schemas["GroupCreate"];
export type GroupMember = Schemas["MemberPublic"];
export type MemberTurnMessage = Schemas["MemberTurnMessage"];
export type GroupEventMessage = Schemas["GroupEventMessage"];
export type Speaking = Schemas["MemberTurnState"];
// A transcript message: the three the model reads plus the app's own, such as notices (ADR-008).
export type Message = Schemas["AgentMessage"];
export type NoticeMessage = Schemas["NoticeMessage"];
export type CompactionSummaryMessage = Schemas["CompactionSummaryMessage"];
export type FileUndoMessage = Schemas["FileUndoMessage"];
export type MemoryRecallMessage = Schemas["MemoryRecallMessage"];
// What changed after a chat's system prompt was frozen, told to the agent with the next message (ADR-100).
export type PromptChangeMessage = Schemas["PromptChangeMessage"];
// Background tasks (ADR-055): one as the task panel lists it, and its result as the transcript keeps it.
export type Task = Schemas["TaskPublic"];
export type TaskResultMessage = Schemas["TaskResultMessage"];
// A turn that wrote files and how undoing it would change them (ADR-050).
export type TurnSnapshot = Schemas["TurnSnapshotPublic"];
export type FileChange = Schemas["FileChange"];
export type UserMessage = Schemas["UserMessage"];
/** An image going with a prompt: pasted bytes as a data URL, or the id of one the chat already stored (ADR-077). */
export type ImageInput = Schemas["ImageInput"];
export type AssistantMessage = Schemas["AssistantMessage"];
export type ToolResultMessage = Schemas["ToolResultMessage"];
export type ToolCall = Schemas["ToolCall"];
export type AgentEvent = Schemas["AgentEvent"];
export type RunSnapshot = Schemas["RunSnapshot"];
// Tool approval (ADR-039): the question a run waits on, how it was settled, and the user's choices.
export type ApprovalRequest = Schemas["ToolApprovalRequestEvent"];
export type ApprovalEnd = Schemas["ToolApprovalEndEvent"];
/** A failed reply being tried again after a wait (ADR-049). */
export type AutoRetry = Schemas["AutoRetryStartEvent"];
/** What became of one of the workspace's AGENTS.md / CLAUDE.md files this run (ADR-041). */
export type ContextFileNote = Schemas["ContextFileNote"];
export type ApprovalDecision = Schemas["Answer"]["decision"];
export type ModelInfo = Schemas["ModelInfo"];
export type ThinkingLevel = Schemas["ThinkingLevel"];
export type ApprovalMode = Schemas["ApprovalMode"];
// The file kinds a session downloads as (ADR-043).
export type ExportFormat = Schemas["ExportFormat"];
export type SkillPublic = Schemas["SkillPublic"];
// A user's own skills, made in the app (ADR-069).
export type SkillSource = SkillPublic["source"];
export type SkillCreate = Schemas["SkillCreate"];
export type SkillUpdate = Schemas["SkillUpdate"];
// Apps a user connects through Composio on the Apps page (ADR-068).
export type ComposioApp = Schemas["AppPublic"];
export type ComposioApps = Schemas["AppsPublic"];
// MCP servers saved on the settings page (ADR-017).
export type McpServer = Schemas["McpServerPublic"];
export type McpServerCreate = Schemas["McpServerCreate"];
export type McpServerUpdate = Schemas["McpServerUpdate"];
export type McpServerTest = Schemas["McpServerTest"];
export type McpSignIn = Schemas["McpSignInPublic"];
// Keys the user's own programs reach their to-dos with (ADR-108); only a key just made carries the key itself.
export type TodoKey = Schemas["TodoKeyPublic"];
export type TodoKeyCreated = Schemas["TodoKeyCreated"];
// The user's own model API keys, one entry per provider (ADR-026).
export type ProviderKey = Schemas["ProviderKeyPublic"];
export type ProviderKeySaved = Schemas["ProviderKeySaved"];
// Saved prompts typed as `/name args`, and the composer's `/` menu (ADR-044).
export type PromptTemplate = Schemas["PromptTemplatePublic"];
export type Memory = Schemas["MemoryPublic"];
export type MemoryList = Schemas["MemoryList"];
export type MemoryCreate = Schemas["MemoryCreate"];
export type PromptTemplateCreate = Schemas["PromptTemplateCreate"];
export type PromptTemplateUpdate = Schemas["PromptTemplateUpdate"];
export type CommandInfo = Schemas["CommandInfo"];
// Playbooks (ADR-057): saved steps a run sends one at a time, and a step as the transcript keeps it.
export type Playbook = Schemas["PlaybookPublic"];
export type PlaybookCreate = Schemas["PlaybookCreate"];
export type PlaybookUpdate = Schemas["PlaybookUpdate"];
export type PlaybookInput = Schemas["PlaybookInput"];
export type PlaybookStep = Playbook["steps"][number];
export type PlaybookStepMessage = Schemas["PlaybookStepMessage"];
// Custom agents (ADR-059): a saved agent, the bodies that make and change one, the built-in default, what an agent
// can be given, and a draft written from a description.
export type Agent = Schemas["AgentPublic"];
export type AgentCreate = Schemas["AgentCreate"];
export type AgentUpdate = Schemas["AgentUpdate"];
export type DefaultAgent = Schemas["DefaultAgent"];
export type AgentOptions = Schemas["AgentOptions"];
export type AgentDraft = Schemas["AgentDraft"];
// Scheduled runs (ADR-046): a schedule, the body that makes one, and each time one fired.
export type Schedule = Schemas["SchedulePublic"];
export type ScheduleCreate = Schemas["ScheduleCreate"];
export type ScheduleStatus = Schemas["ScheduleStatus"];
export type Frequency = Schedule["frequency"];
export type ScheduleFire = Schemas["FirePublic"];
// `@` mentions (ADR-064): what the composer sends, and the block a sent prompt keeps for each.
export type Mention = Schemas["Mention"];
export type MentionContent = Schemas["MentionContent"];

/** Turn an openapi-fetch error body into a readable message. */
export function errorMessage(error: unknown): string {
  if (error && typeof error === "object" && "detail" in error) {
    const detail = (error as { detail: unknown }).detail;
    if (typeof detail === "string") return detail;
    // A refusal with a code (ADR-026) carries its text in `message`.
    if (detail && typeof detail === "object" && "message" in detail) return String(detail.message);
    // FastAPI's validation errors: a list of `{ loc, msg }`; the messages are enough for the user.
    if (Array.isArray(detail)) return detail.map((d) => String(d?.msg ?? d).replace(/^Value error, /, "")).join(" ");
  }
  return error instanceof Error ? error.message : "Something went wrong. Try again.";
}
