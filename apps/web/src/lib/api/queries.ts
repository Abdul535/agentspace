"use client";

import {
  keepPreviousData,
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
  type InfiniteData,
  type QueryClient,
  type QueryKey,
} from "@tanstack/react-query";

import {
  api,
  errorMessage,
  type SessionListItem,
  type SessionStatus,
  type AgentCreate,
  type GroupCreate,
  type AgentUpdate,
  type McpServerCreate,
  type MemoryCreate,
  type McpServerUpdate,
  type PlaybookCreate,
  type PlaybookUpdate,
  type PromptTemplateCreate,
  type PromptTemplateUpdate,
  type SkillCreate,
  type SkillUpdate,
  type ScheduleCreate,
  type ScheduleStatus,
  type SessionCreate,
  type SessionDetail,
  type ApprovalMode,
  type ImageInput,
  type ThinkingLevel,
} from "./client";
import { mcpAdminHeaders } from "./mcp-admin-token";
import { pollAfter } from "./rate-limit";
import { catchUpTranscript } from "./transcript";

export const queryKeys = {
  // The start of every chat's own queries: the chat, its undo points and tasks. Its transcript is under a root of its
  // own, `transcriptKey` (ADR-077), so refetching the chat never reloads every page of it. `session(id)` is a prefix of
  // `snapshots(id)` and `tasks(id)`: refetch or invalidate the chat alone with `exact: true`, or those come along.
  sessions: ["sessions"] as const,
  session: (id: string) => ["sessions", id] as const,
  // The chat list, one per search (ADR-076). Under a root of its own, so refetching chats never reloads its pages.
  sessionLists: ["session-list"] as const,
  sessionList: (search: string) => ["session-list", search] as const,
  sessionStatus: ["session-status"] as const,
  models: ["models"] as const,
  skills: ["skills"] as const,
  skill: (name: string) => ["skills", name] as const,
  mcpServers: ["mcp-servers"] as const,
  todoKeys: ["todo-keys"] as const,
  composioApps: ["composio-apps"] as const,
  providerKeys: ["provider-keys"] as const,
  promptTemplates: ["prompt-templates"] as const,
  memories: ["memories"] as const,
  commands: ["commands"] as const,
  schedules: ["schedules"] as const,
  playbooks: ["playbooks"] as const,
  agents: ["agents"] as const,
  defaultAgent: ["agents", "default"] as const,
  agentOptions: ["agents", "options"] as const,
  scheduleFires: (id: string) => ["schedules", id, "fires"] as const,
  snapshots: (id: string) => ["sessions", id, "snapshots"] as const,
  tasks: (id: string) => ["sessions", id, "tasks"] as const,
};

/** Chats in a page of the list; the API allows up to 100. */
export const CHAT_PAGE_SIZE = 50;
/** The longest search the list takes: the API's limit. */
export const CHAT_SEARCH_MAX_LENGTH = 200;
/** What the list calls a chat with no title. Searching for it finds those chats: the API knows the name too. */
export const UNTITLED_CHAT = "Untitled chat";
// How often the status is asked for while one of the user's chats runs, and while none does (ADR-076).
const STATUS_POLL_RUNNING_MS = 3_000;
const STATUS_POLL_IDLE_MS = 30_000;

/** A page of the chat list as cached: its chats, and the cursor of the page after it (null after the last). */
type ChatPage = { items: SessionListItem[]; next: string | null };
type ChatPages = InfiniteData<ChatPage, string | null>;

// One page of the user's chats whose title holds `search`, after `cursor`, or from the top when it's null.
async function fetchChatPage(search: string, cursor: string | null): Promise<ChatPage> {
  const { data, error } = await api.GET("/sessions", {
    params: { query: { limit: CHAT_PAGE_SIZE, ...(search ? { search } : {}), ...(cursor ? { cursor } : {}) } },
  });
  if (error) throw new Error(errorMessage(error));
  // A short page is the last. An API from before paging sends every chat, without cursors: one page.
  return { items: data, next: data.length < CHAT_PAGE_SIZE ? null : (data.at(-1)?.cursor ?? null) };
}

// The loaded pages as one list. A refreshed first page can hold a chat that a page loaded after it holds too: the
// chat is shown once, where it first comes.
function chatsOf(pages: ChatPages): SessionListItem[] {
  const seen = new Set<string>();
  return pages.pages
    .flatMap((page) => page.items)
    .filter((chat) => {
      if (seen.has(chat.id)) return false;
      seen.add(chat.id);
      return true;
    });
}

// The user's chats, the most recently active first, a page at a time as the list is scrolled (ADR-076). `search`
// keeps those whose title holds it; the API searches, so chats not loaded yet are found too. Never refetched whole:
// when the list changes, `useSessionStatus` brings its first page up to date and the pages below stay put.
export function useSessionList(search: string) {
  return useInfiniteQuery({
    queryKey: queryKeys.sessionList(search),
    queryFn: ({ pageParam }) => fetchChatPage(search, pageParam),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next,
    select: chatsOf,
    staleTime: Infinity,
    // A new search keeps the last one's chats on screen until its own arrive, instead of blanking the list.
    placeholderData: keepPreviousData,
  });
}

// Which of the user's chats run or wait for their approval, asked for in place of the list: every few seconds while
// one runs, rarely otherwise (ADR-076). When its `list_version` moves, the lists on screen refresh their first page.
export function useSessionStatus() {
  const queryClient = useQueryClient();
  return useQuery({
    queryKey: queryKeys.sessionStatus,
    queryFn: async (): Promise<SessionStatus> => {
      const { data, error } = await api.GET("/sessions/status");
      if (error) throw new Error(errorMessage(error));
      const before = queryClient.getQueryData<SessionStatus>(queryKeys.sessionStatus);
      // The first answer has nothing to compare with: the lists loaded beside it.
      if (before === undefined || before.list_version === data.list_version) return data;
      try {
        await refreshChatLists(queryClient);
        return data;
      } catch {
        // The lists are still at the old version: keep it, so the next poll tries again.
        return { ...data, list_version: before.list_version };
      }
    },
    // Refused over a rate limit, it waits for its budget instead (ADR-085).
    refetchInterval: (query) =>
      pollAfter(query.state.error, query.state.data?.running.length ? STATUS_POLL_RUNNING_MS : STATUS_POLL_IDLE_MS),
  });
}

// Brings each loaded list up to date by fetching its first page again; the pages loaded below it stay where they
// are, so nothing the user scrolled to moves. A search no longer on screen is dropped instead, to load afresh if it's
// typed again; the whole list is kept, since clearing the search shows it at once.
async function refreshChatLists(queryClient: QueryClient) {
  queryClient.removeQueries({
    queryKey: queryKeys.sessionLists,
    type: "inactive",
    predicate: (list) => list.queryKey[1] !== "",
  });
  const loaded = queryClient
    .getQueryCache()
    // One still loading its first page will show a list at least as new as this.
    .findAll({ queryKey: queryKeys.sessionLists, predicate: (list) => list.state.data !== undefined });
  await Promise.all(
    loaded.map(async (list) => {
      const [, search] = list.queryKey as ReturnType<typeof queryKeys.sessionList>;
      const head = await fetchChatPage(search, null);
      await rewriteList(queryClient, list.queryKey, (pages) => withHead(pages, head));
    }),
  );
}

// Rewrites one loaded list's pages. A page still loading into it is stopped first, since it would land on the pages
// it started from and undo the rewrite; the end of the list, still in view, asks for it again.
async function rewriteList(queryClient: QueryClient, queryKey: QueryKey, rewrite: (pages: ChatPages) => ChatPages) {
  await queryClient.cancelQueries({ queryKey, exact: true });
  queryClient.setQueryData<ChatPages>(queryKey, (pages) => pages && rewrite(pages));
}

// The pages with `head`, the list's first page as it is now, on top. The chats it holds leave the pages below (they
// moved up). One that would rank above its last chat but isn't in it has left the list, archived elsewhere, so it
// goes too. With one page loaded, or a head with no page after it, the head is the whole list.
function withHead(pages: ChatPages, head: ChatPage): ChatPages {
  const last = head.items.at(-1);
  if (pages.pages.length === 1 || head.next === null || last === undefined) {
    return { pages: [head], pageParams: [null] };
  }
  const inHead = new Set(head.items.map((chat) => chat.id));
  const stays = (chat: SessionListItem) => !inHead.has(chat.id) && ranksBelow(chat, last);
  const [first, ...rest] = pages.pages;
  return {
    pages: [
      { items: [...head.items, ...first.items.filter(stays)], next: first.next },
      ...rest.map((page) => ({ items: page.items.filter(stays), next: page.next })),
    ],
    pageParams: pages.pageParams,
  };
}

// Whether `chat` comes after `other` in the list, in the API's order: less recently active, or as recent with a
// smaller id. Times compare to the millisecond, close enough for telling which side of a page's end a chat is on.
function ranksBelow(chat: SessionListItem, other: SessionListItem): boolean {
  const at = Date.parse(chat.updated_at);
  const otherAt = Date.parse(other.updated_at);
  return at < otherAt || (at === otherAt && chat.id < other.id);
}

// Hides a chat from the list; the API refuses (409) while it runs. Every loaded list drops it at once, then the
// status is asked for again, not waited on: the list's version moved, and anything else that changed shows with it.
export function useArchiveSession() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (id: string) => {
      const { error } = await api.POST("/sessions/{session_id}/archive", { params: { path: { session_id: id } } });
      if (error) throw new Error(errorMessage(error));
    },
    onSuccess: async (_data, id) => {
      const loaded = queryClient
        .getQueryCache()
        .findAll({ queryKey: queryKeys.sessionLists, predicate: (list) => list.state.data !== undefined });
      await Promise.all(
        loaded.map((list) =>
          rewriteList(queryClient, list.queryKey, (pages) => ({
            ...pages,
            pages: pages.pages.map((page) => ({ ...page, items: page.items.filter((chat) => chat.id !== id) })),
          })),
        ),
      );
      void queryClient.invalidateQueries({ queryKey: queryKeys.sessionStatus });
    },
  });
}

// The chat and what its page shows besides the transcript, which comes a page at a time (ADR-077). When the chat holds
// more messages than the loaded transcript (another tab, a schedule, a switch's notice), the transcript catches up.
export function useSession(id: string) {
  return useQuery(sessionQuery(useQueryClient(), id));
}

/** The query `useSession` runs, so a chat about to open can start loading it first (`useStartChat`). */
export function sessionQuery(queryClient: QueryClient, id: string) {
  return {
    queryKey: queryKeys.session(id),
    queryFn: async () => {
      const { data, error } = await api.GET("/sessions/{session_id}", {
        params: { path: { session_id: id } },
      });
      if (error) throw new Error(errorMessage(error));
      // An API older than ADR-077 says no length: its transcript came whole.
      catchUpTranscript(queryClient, id, data.length ?? 0);
      return data;
    },
  };
}

// The chat's background tasks (ADR-055); polled while one runs. When one ends, the session is refetched so the
// chat sees (and attaches to) the run that brings its result to the agent, and the sidebar's status shows it running.
export function useTasks(sessionId: string) {
  const queryClient = useQueryClient();
  return useQuery({
    queryKey: queryKeys.tasks(sessionId),
    queryFn: async () => {
      const { data, error } = await api.GET("/sessions/{session_id}/tasks", {
        params: { path: { session_id: sessionId } },
      });
      if (error) throw new Error(errorMessage(error));
      const before = queryClient.getQueryData<typeof data>(queryKeys.tasks(sessionId));
      const wasRunning = new Set(before?.filter((t) => t.status === "running").map((t) => t.id));
      if (data.some((t) => t.status !== "running" && wasRunning.has(t.id))) {
        void queryClient.invalidateQueries({ queryKey: queryKeys.session(sessionId), exact: true });
        void queryClient.invalidateQueries({ queryKey: queryKeys.sessionStatus });
      }
      return data;
    },
    refetchInterval: (query) =>
      query.state.data?.some((t) => t.status === "running") ? pollAfter(query.state.error, 2000) : false,
  });
}

// Stop one background task; the list refetches to show how it ended.
export function useStopTask(sessionId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (taskId: string) => {
      const { data, error } = await api.POST("/sessions/{session_id}/tasks/{task_id}/stop", {
        params: { path: { session_id: sessionId, task_id: taskId } },
      });
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    onSettled: () => queryClient.invalidateQueries({ queryKey: queryKeys.tasks(sessionId) }),
  });
}

// Makes a chat with the settings picked before its first message; left out, a setting takes the default (ADR-059,
// ADR-097). The status is asked for again, not waited on: the new chat moved the list's version, so the sidebar lists
// it, and the caller opens the chat meanwhile.
export function useCreateSession() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (settings: SessionCreate = {}) => {
      const { data, error } = await api.POST("/sessions", { body: settings });
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.sessionStatus });
    },
  });
}

// Makes a group of the user's agents (ADR-110). As with a new chat, the status brings it into the sidebar's list.
export function useCreateGroup() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (body: Omit<GroupCreate, "approval_mode">) => {
      const { data, error } = await api.POST("/groups", { body: { ...body, approval_mode: "ask" } });
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.sessionStatus });
    },
  });
}

// After an agent joined or left: the group's members, and the line saying so, which its new length brings in (ADR-077).
// Waited for, so the panel's button spins until the list shows the change; after a refusal too, since it may mean
// another tab changed the group first.
function useRefreshGroup(groupId: string) {
  const queryClient = useQueryClient();
  return () =>
    Promise.all([
      queryClient.invalidateQueries({ queryKey: queryKeys.session(groupId), exact: true }),
      queryClient.invalidateQueries({ queryKey: queryKeys.sessionStatus }),
    ]);
}

// Adds one of the user's agents to a group; the API refuses (409) while its agents talk.
export function useAddMember(groupId: string) {
  const refresh = useRefreshGroup(groupId);
  return useMutation({
    mutationFn: async (agentId: string) => {
      const { error } = await api.POST("/groups/{group_id}/members", {
        params: { path: { group_id: groupId } },
        body: { agent_id: agentId },
      });
      if (error) throw new Error(errorMessage(error));
    },
    onSettled: refresh,
  });
}

// Takes a member out of a group; what it said stays. Refused (409) while its agents talk.
export function useRemoveMember(groupId: string) {
  const refresh = useRefreshGroup(groupId);
  return useMutation({
    mutationFn: async (memberId: string) => {
      const { error } = await api.DELETE("/groups/{group_id}/members/{member_id}", {
        params: { path: { group_id: groupId, member_id: memberId } },
      });
      if (error) throw new Error(errorMessage(error));
    },
    onSettled: refresh,
  });
}

// Takes back an "Always allow" of a group's member: it is kept on the member's own chat, and listed with the group's.
export function useMemberAllowedTools(groupId: string) {
  const queryClient = useQueryClient();
  const refresh = useRefreshGroup(groupId);
  return useMutation({
    mutationFn: async ({ sessionId, tools }: { sessionId: string; tools: string[] }) => {
      const { error } = await api.PATCH("/sessions/{session_id}", {
        params: { path: { session_id: sessionId } },
        body: { allowed_tools: tools },
      });
      if (error) throw new Error(errorMessage(error));
    },
    // Awaited, so the row stays busy until the list without it is here.
    onSettled: (_data, _error, { sessionId }) =>
      Promise.all([refresh(), queryClient.invalidateQueries({ queryKey: queryKeys.session(sessionId), exact: true })]),
  });
}

// The model catalog; the API caches it for an hour, so there's no point refetching sooner.
export function useModels() {
  return useQuery({
    queryKey: queryKeys.models,
    queryFn: async () => {
      const { data, error } = await api.GET("/models");
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    staleTime: 60 * 60 * 1000,
  });
}

/** Session settings a PATCH can change; fields left out stay as they are. */
export type SessionChange = {
  model?: string;
  thinking_level?: ThinkingLevel;
  allowed_tools?: string[];
  /** Ask before risky tools, or let every call run without asking (ADR-063). */
  approval_mode?: ApprovalMode;
  /** Only before the first message (ADR-059); null runs it as the default agent. */
  agent_id?: string | null;
};

// Switches a session's model, thinking level or always-allowed tools; the cached session keeps what it had and takes the change.
export function useUpdateSession(id: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (change: SessionChange) => {
      const { data, error } = await api.PATCH("/sessions/{session_id}", {
        params: { path: { session_id: id } },
        body: change,
      });
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    onSuccess: (session) => {
      queryClient.setQueryData<SessionDetail>(queryKeys.session(id), (old) => old && { ...old, ...session });
      // Refetched too: a switch adds a notice to the transcript, which the PATCH response doesn't carry; the chat's new
      // length brings it in (ADR-077). That notice is activity, so the chat may move up the list: the status says so.
      return Promise.all([
        queryClient.invalidateQueries({ queryKey: queryKeys.session(id), exact: true }),
        queryClient.invalidateQueries({ queryKey: queryKeys.sessionStatus }),
      ]);
    },
  });
}

// Skills on the shared shelf; the API rescans on every request, so refetch on each mount and window focus. `enabled`
// false waits until they're shown, e.g. the `@` menu opening, so a chat doesn't rescan the shelf just by opening.
export function useSkills(enabled = true) {
  return useQuery({
    enabled,
    queryKey: queryKeys.skills,
    queryFn: async () => {
      const { data, error } = await api.GET("/skills");
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    staleTime: 0,
  });
}

// One skill's instructions, read fresh from its SKILL.md.
export function useSkill(name: string) {
  return useQuery({
    queryKey: queryKeys.skill(name),
    queryFn: async () => {
      const { data, error } = await api.GET("/skills/{name}", { params: { path: { name } } });
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    staleTime: 0,
    retry: false,
  });
}

// A text file inside a skill's folder, e.g. one of its references.
export function useSkillFile(name: string, path: string) {
  return useQuery({
    queryKey: [...queryKeys.skill(name), "files", path] as const,
    queryFn: async () => {
      const { data, error } = await api.GET("/skills/{name}/files/{path}", { params: { path: { name, path } } });
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    staleTime: 0,
    retry: false,
  });
}

// A change to the user's skills also changes the `/` menu and what an agent can be granted, so all refetch.
function useInvalidateSkills() {
  const queryClient = useQueryClient();
  return () =>
    Promise.all([
      queryClient.invalidateQueries({ queryKey: queryKeys.skills }),
      queryClient.invalidateQueries({ queryKey: queryKeys.commands }),
      queryClient.invalidateQueries({ queryKey: queryKeys.agentOptions }),
    ]);
}

// Saves a new skill of the user's own (ADR-069); a taken name or the per-user limit comes back as an error.
export function useCreateSkill() {
  const invalidate = useInvalidateSkills();
  return useMutation({
    mutationFn: async (body: SkillCreate) => {
      const { data, error } = await api.POST("/skills", { body });
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    onSuccess: invalidate,
  });
}

// Changes one of the user's skills: its description or instructions (its name never changes).
export function useUpdateSkill() {
  const invalidate = useInvalidateSkills();
  return useMutation({
    mutationFn: async ({ name, change }: { name: string; change: SkillUpdate }) => {
      const { data, error } = await api.PATCH("/skills/{name}", { params: { path: { name } }, body: change });
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    onSuccess: invalidate,
  });
}

// Deletes one of the user's skills; agents granted it lose it from their next run.
export function useDeleteSkill() {
  const queryClient = useQueryClient();
  const invalidate = useInvalidateSkills();
  return useMutation({
    mutationFn: async (name: string) => {
      const { error } = await api.DELETE("/skills/{name}", { params: { path: { name } } });
      if (error) throw new Error(errorMessage(error));
    },
    onSuccess: async (_data, name) => {
      // Dropped, not refetched: its page is being left, and a refetch would only 404.
      queryClient.removeQueries({ queryKey: queryKeys.skill(name) });
      await invalidate();
    },
  });
}

// The MCP servers on the settings page, and whether the API starts them at all (ADR-017).
export function useMcpServers() {
  return useQuery({
    queryKey: queryKeys.mcpServers,
    queryFn: async () => {
      const { data, error } = await api.GET("/mcp-servers");
      if (error) throw new Error(errorMessage(error));
      return data;
    },
  });
}

// Saves a new MCP server; sessions pick it up on their next message.
export function useCreateMcpServer() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (body: McpServerCreate) => {
      const { data, error } = await api.POST("/mcp-servers", { body, headers: mcpAdminHeaders() });
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: queryKeys.mcpServers }),
  });
}

// Adds our own to-do server, with a random key the API makes and keeps (ADR-107); pending until the list shows it.
export function useAddTodoServer() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async () => {
      const { data, error } = await api.POST("/mcp-servers/todo");
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: queryKeys.mcpServers }),
  });
}

// The keys for the user's own programs, such as a coding agent, and the address they use (ADR-108). While the key
// `watchId` waits for its first use, it looks again every 5 s.
export function useTodoKeys({ watchId }: { watchId?: string }) {
  return useQuery({
    queryKey: queryKeys.todoKeys,
    queryFn: async () => {
      const { data, error } = await api.GET("/todo-keys");
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    refetchInterval: (query) =>
      query.state.data?.keys.some((key) => key.id === watchId && key.last_used_at === null)
        ? pollAfter(query.state.error, 5000)
        : false,
  });
}

// Makes a key. Its answer is the only one that ever has the key in it, so the caller must show it; no retry, as a
// second try after a lost answer would only find the name taken.
export function useCreateTodoKey() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (name: string) => {
      const { data, error } = await api.POST("/todo-keys", { body: { name } });
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    // Not awaited: the key shows at once, and the list catches up. Also after a failure, which may have made it.
    onSettled: () => void queryClient.invalidateQueries({ queryKey: queryKeys.todoKeys }),
  });
}

// Ends a key at once; pending until the list no longer shows it.
export function useDeleteTodoKey() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (id: string) => {
      const { error } = await api.DELETE("/todo-keys/{key_id}", { params: { path: { key_id: id } } });
      if (error) throw new Error(errorMessage(error));
    },
    // Also after a failure: another tab may have deleted it first.
    onSettled: () => queryClient.invalidateQueries({ queryKey: queryKeys.todoKeys }),
  });
}

// Changes an MCP server; the API restarts its processes with the new settings when next needed.
export function useUpdateMcpServer() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ id, change }: { id: string; change: McpServerUpdate }) => {
      const { data, error } = await api.PATCH("/mcp-servers/{server_id}", {
        params: { path: { server_id: id } },
        body: change,
        headers: mcpAdminHeaders(),
      });
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: queryKeys.mcpServers }),
  });
}

// Deletes an MCP server and stops its processes.
export function useDeleteMcpServer() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (id: string) => {
      const { error } = await api.DELETE("/mcp-servers/{server_id}", {
        params: { path: { server_id: id } },
        headers: mcpAdminHeaders(),
      });
      if (error) throw new Error(errorMessage(error));
    },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: queryKeys.mcpServers }),
  });
}

// Starts a server once and lists its tools; a server that fails still answers 200 with `ok: false`.
export function useTestMcpServer() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (id: string) => {
      const { data, error } = await api.POST("/mcp-servers/{server_id}/test", {
        params: { path: { server_id: id } },
        headers: mcpAdminHeaders(),
      });
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    // A test can find that a server wants a sign-in, or that one expired (ADR-047): the list shows it.
    onSuccess: () => queryClient.invalidateQueries({ queryKey: queryKeys.mcpServers }),
  });
}

// Starts an OAuth sign-in to a remote server and sends this tab to the provider's page (ADR-047).
// The provider sends it back to /mcp with the result, so success has no callback here.
export function useStartMcpSignIn() {
  return useMutation({
    mutationFn: async (id: string) => {
      const { data, error } = await api.POST("/mcp-servers/{server_id}/sign-in", {
        params: { path: { server_id: id } },
      });
      if (error) throw new Error(errorMessage(error));
      window.location.assign(data.authorization_url);
      // Stay pending while the browser leaves, so the button keeps its spinner instead of flashing back.
      await new Promise(() => {});
    },
  });
}

// Signs out of a remote server: its tokens are revoked and forgotten.
export function useDisconnectMcpServer() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (id: string) => {
      const { error } = await api.DELETE("/mcp-servers/{server_id}/sign-in", {
        params: { path: { server_id: id } },
      });
      if (error) throw new Error(errorMessage(error));
    },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: queryKeys.mcpServers }),
  });
}

// Each provider and whether the user has saved their own key for it (ADR-026).
export function useProviderKeys() {
  return useQuery({
    queryKey: queryKeys.providerKeys,
    queryFn: async () => {
      const { data, error } = await api.GET("/provider-keys");
      if (error) throw new Error(errorMessage(error));
      return data;
    },
  });
}

// Checks a key with its provider and saves it; a key the provider refuses comes back as an error.
export function useSaveProviderKey() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ provider, apiKey }: { provider: string; apiKey: string }) => {
      const { data, error } = await api.PUT("/provider-keys/{provider}", {
        params: { path: { provider } },
        body: { api_key: apiKey },
      });
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: queryKeys.providerKeys }),
  });
}

// Removes the user's key; their sessions can't run until they add one again.
export function useDeleteProviderKey() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (provider: string) => {
      const { error } = await api.DELETE("/provider-keys/{provider}", { params: { path: { provider } } });
      if (error) throw new Error(errorMessage(error));
    },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: queryKeys.providerKeys }),
  });
}

// The user's prompt templates for the templates page (ADR-044).
export function usePromptTemplates() {
  return useQuery({
    queryKey: queryKeys.promptTemplates,
    queryFn: async () => {
      const { data, error } = await api.GET("/prompt-templates");
      if (error) throw new Error(errorMessage(error));
      return data;
    },
  });
}

// A change to the templates also changes the composer's menu, so both refetch.
function useInvalidateTemplates() {
  const queryClient = useQueryClient();
  return () =>
    Promise.all([
      queryClient.invalidateQueries({ queryKey: queryKeys.promptTemplates }),
      queryClient.invalidateQueries({ queryKey: queryKeys.commands }),
    ]);
}

// Saves a new template; a taken name or the per-user limit comes back as an error.
export function useCreatePromptTemplate() {
  const invalidate = useInvalidateTemplates();
  return useMutation({
    mutationFn: async (body: PromptTemplateCreate) => {
      const { data, error } = await api.POST("/prompt-templates", { body });
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    onSuccess: invalidate,
  });
}

// Changes a template's name, description or body.
export function useUpdatePromptTemplate() {
  const invalidate = useInvalidateTemplates();
  return useMutation({
    mutationFn: async ({ id, change }: { id: string; change: PromptTemplateUpdate }) => {
      const { data, error } = await api.PATCH("/prompt-templates/{template_id}", {
        params: { path: { template_id: id } },
        body: change,
      });
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    onSuccess: invalidate,
  });
}

// Deletes a template; its command stops working at once.
export function useDeletePromptTemplate() {
  const invalidate = useInvalidateTemplates();
  return useMutation({
    mutationFn: async (id: string) => {
      const { error } = await api.DELETE("/prompt-templates/{template_id}", {
        params: { path: { template_id: id } },
      });
      if (error) throw new Error(errorMessage(error));
    },
    onSuccess: invalidate,
  });
}

// The user's long-term memories and the reflector's last pass, for the Memory page (ADR-065).
export function useMemories() {
  return useQuery({
    queryKey: queryKeys.memories,
    queryFn: async () => {
      const { data, error } = await api.GET("/memories");
      if (error) throw new Error(errorMessage(error));
      return data;
    },
  });
}

// Saves a memory the user wrote; a duplicate, a secret or a full memory comes back as an error.
export function useCreateMemory() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (body: MemoryCreate) => {
      const { data, error } = await api.POST("/memories", { body });
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: queryKeys.memories }),
  });
}

// Rewrites a memory from the version the page showed; a stale version is a 409 that says to reload.
export function useUpdateMemory() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ id, version, content }: { id: string; version: number; content: string }) => {
      const { data, error } = await api.PATCH("/memories/{memory_id}", {
        params: { path: { memory_id: id } },
        body: { version, content },
      });
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    onSettled: () => queryClient.invalidateQueries({ queryKey: queryKeys.memories }),
  });
}

// Forgets a memory; no later run sees it.
export function useDeleteMemory() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (id: string) => {
      const { error } = await api.DELETE("/memories/{memory_id}", { params: { path: { memory_id: id } } });
      if (error) throw new Error(errorMessage(error));
    },
    onSettled: () => queryClient.invalidateQueries({ queryKey: queryKeys.memories }),
  });
}

// The composer's `/` menu: templates, then skills. Fetched only once the menu first opens.
export function useCommands(enabled: boolean) {
  return useQuery({
    queryKey: queryKeys.commands,
    queryFn: async () => {
      const { data, error } = await api.GET("/commands");
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    enabled,
    staleTime: 30 * 1000,
  });
}

// Turns typed `/name args` into the prompt to send; refusals (unknown command, missing arguments) are errors.
export function useExpandCommand() {
  return useMutation({
    mutationFn: async (text: string) => {
      const { data, error } = await api.POST("/commands/expand", { body: { text } });
      if (error) throw new Error(errorMessage(error));
      return data;
    },
  });
}

// The user's schedules (ADR-046); polled, since a worker fires them and their runs end without this page asking.
export function useSchedules() {
  return useQuery({
    queryKey: queryKeys.schedules,
    queryFn: async () => {
      const { data, error } = await api.GET("/schedules");
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    refetchInterval: (query) =>
      pollAfter(
        query.state.error,
        query.state.data?.some((s) => s.last_fire?.run_status === "queued" || s.last_fire?.run_status === "running")
          ? 3000
          : 15000,
      ),
  });
}

export function useCreateSchedule() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (body: ScheduleCreate) => {
      const { data, error } = await api.POST("/schedules", { body });
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: queryKeys.schedules, exact: true }),
  });
}

// Pause or resume; the list takes the returned schedule at once (its next run changes on resume).
export function useSetScheduleStatus() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ id, status }: { id: string; status: ScheduleStatus }) => {
      const { data, error } = await api.PATCH("/schedules/{schedule_id}", {
        params: { path: { schedule_id: id } },
        body: { status },
      });
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: queryKeys.schedules, exact: true }),
  });
}

export function useDeleteSchedule() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (id: string) => {
      const { error } = await api.DELETE("/schedules/{schedule_id}", { params: { path: { schedule_id: id } } });
      if (error) throw new Error(errorMessage(error));
    },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: queryKeys.schedules, exact: true }),
  });
}

// A schedule's past runs, newest first, a page at a time; only fetched while its history is open.
export function useScheduleFires(id: string, enabled: boolean) {
  return useInfiniteQuery({
    queryKey: queryKeys.scheduleFires(id),
    queryFn: async ({ pageParam }) => {
      const { data, error } = await api.GET("/schedules/{schedule_id}/fires", {
        params: { path: { schedule_id: id }, query: pageParam ? { before: pageParam } : {} },
      });
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_before ?? null,
    enabled,
  });
}

// The session's turns that wrote files, with what undoing each would change (ADR-050); refreshed when a run ends.
export function useTurnSnapshots(sessionId: string) {
  return useQuery({
    queryKey: queryKeys.snapshots(sessionId),
    queryFn: async () => {
      const { data, error } = await api.GET("/sessions/{session_id}/snapshots", {
        params: { path: { session_id: sessionId } },
      });
      if (error) throw new Error(errorMessage(error));
      return data;
    },
  });
}

/** Where a branch starts (ADR-054): how many messages to copy, and for "edit and resend" the message to send. */
export type BranchRequest = { keep: number; prompt?: { content: string; images: ImageInput[] } };

// Makes a new chat from this one's first `keep` messages; the caller opens it, where the file copy (and any resent prompt) runs.
export function useCreateBranch(sessionId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (request: BranchRequest) => {
      const { data, error } = await api.POST("/sessions/{session_id}/branches", {
        params: { path: { session_id: sessionId } },
        // An edit carries no mentions (the server refuses them there): only its text and images are resent.
        body: { keep: request.keep, prompt: request.prompt && { ...request.prompt, mentions: [] } },
      });
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    // The sidebar lists the new chat (its status sees the list's version move), and the source lists it under the
    // message it came from.
    onSuccess: () =>
      Promise.all([
        queryClient.invalidateQueries({ queryKey: queryKeys.sessionStatus }),
        queryClient.invalidateQueries({ queryKey: queryKeys.session(sessionId), exact: true }),
      ]),
  });
}

// The user's playbooks (ADR-057), sorted by name.
export function usePlaybooks(enabled = true) {
  return useQuery({
    queryKey: queryKeys.playbooks,
    queryFn: async () => {
      const { data, error } = await api.GET("/playbooks");
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    enabled,
  });
}

export function useCreatePlaybook() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (body: PlaybookCreate) => {
      const { data, error } = await api.POST("/playbooks", { body });
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: queryKeys.playbooks, exact: true }),
  });
}

// Saves a new version; a 409 means another tab saved first (its message says to reload).
export function useUpdatePlaybook() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ id, change }: { id: string; change: PlaybookUpdate }) => {
      const { data, error } = await api.PATCH("/playbooks/{playbook_id}", {
        params: { path: { playbook_id: id } },
        body: change,
      });
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    onSettled: () => queryClient.invalidateQueries({ queryKey: queryKeys.playbooks, exact: true }),
  });
}

// Deletes a playbook; refused (409) while another embeds it.
export function useDeletePlaybook() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (id: string) => {
      const { error } = await api.DELETE("/playbooks/{playbook_id}", { params: { path: { playbook_id: id } } });
      if (error) throw new Error(errorMessage(error));
    },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: queryKeys.playbooks, exact: true }),
  });
}

// The user's custom agents (ADR-059), sorted by name, each with how many chats run as it.
export function useAgents(enabled = true) {
  return useQuery({
    queryKey: queryKeys.agents,
    queryFn: async () => {
      const { data, error } = await api.GET("/agents");
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    enabled,
  });
}

// The built-in agent a chat without one runs as; it changes only with the server's settings.
export function useDefaultAgent() {
  return useQuery({
    queryKey: queryKeys.defaultAgent,
    queryFn: async () => {
      const { data, error } = await api.GET("/agents/default");
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    staleTime: 60 * 60 * 1000,
  });
}

// What an agent can be given: tools, skills and the user's MCP servers, for the form.
export function useAgentOptions(enabled = true) {
  return useQuery({
    queryKey: queryKeys.agentOptions,
    queryFn: async () => {
      const { data, error } = await api.GET("/agents/options");
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    enabled,
  });
}

// Saves a new agent; 409 when the name is taken, 422 when a pick no longer exists.
export function useCreateAgent() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (body: AgentCreate) => {
      const { data, error } = await api.POST("/agents", { body });
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: queryKeys.agents, exact: true }),
  });
}

// Saves a new version; a 409 means another tab saved first (its message says to reload). Chats show a rename too.
export function useUpdateAgent() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ id, change }: { id: string; change: AgentUpdate }) => {
      const { data, error } = await api.PATCH("/agents/{agent_id}", { params: { path: { agent_id: id } }, body: change });
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    onSettled: () =>
      Promise.all([
        queryClient.invalidateQueries({ queryKey: queryKeys.agents, exact: true }),
        queryClient.invalidateQueries({ queryKey: queryKeys.sessions }),
      ]),
  });
}

// Deletes an agent; its chats can be read but no longer run, so they are refetched to say so.
export function useDeleteAgent() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (id: string) => {
      const { error } = await api.DELETE("/agents/{agent_id}", { params: { path: { agent_id: id } } });
      if (error) throw new Error(errorMessage(error));
    },
    onSuccess: () =>
      Promise.all([
        queryClient.invalidateQueries({ queryKey: queryKeys.agents, exact: true }),
        queryClient.invalidateQueries({ queryKey: queryKeys.sessions }),
      ]),
  });
}

// "Describe it": one model call drafts an agent for the user to review; nothing is saved.
export function useDraftAgent() {
  return useMutation({
    mutationFn: async (description: string) => {
      const { data, error } = await api.POST("/agents/draft", { body: { description } });
      if (error) throw new Error(errorMessage(error));
      return data;
    },
  });
}

// The Apps page's list (ADR-068): all apps a page at a time, matching `search`, or only the connected ones.
export function useComposioApps({ search, connected }: { search: string; connected: boolean }) {
  return useInfiniteQuery({
    queryKey: [...queryKeys.composioApps, { search, connected }] as const,
    queryFn: async ({ pageParam }) => {
      const { data, error } = await api.GET("/composio/apps", {
        params: { query: { search, connected, ...(pageParam ? { cursor: pageParam } : {}) } },
      });
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor ?? null,
  });
}

// Asks for Composio's sign-in page for one app; the caller opens it in a new tab.
export function useConnectComposioApp() {
  return useMutation({
    mutationFn: async (slug: string) => {
      const { data, error } = await api.POST("/composio/apps/{slug}/connect", { params: { path: { slug } } });
      if (error) throw new Error(errorMessage(error));
      return data.url;
    },
  });
}

// Removes the user's sign-in to one app; the agent loses it from its next message.
export function useDisconnectComposioApp() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (slug: string) => {
      const { error } = await api.DELETE("/composio/apps/{slug}/connection", { params: { path: { slug } } });
      if (error) throw new Error(errorMessage(error));
    },
    // Settled, not success: a 404 means it was already gone, and the list should show that too.
    onSettled: () => queryClient.invalidateQueries({ queryKey: queryKeys.composioApps }),
  });
}
