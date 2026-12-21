"use client";

import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import {
  api,
  errorMessage,
  type AgentCreate,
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
  type SessionDetail,
  type ApprovalMode,
  type ThinkingLevel,
} from "./client";
import { mcpAdminHeaders } from "./mcp-admin-token";

export const queryKeys = {
  sessions: ["sessions"] as const,
  session: (id: string) => ["sessions", id] as const,
  models: ["models"] as const,
  skills: ["skills"] as const,
  skill: (name: string) => ["skills", name] as const,
  mcpServers: ["mcp-servers"] as const,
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

// The sidebar's session list; polled so a run started or finished elsewhere shows up, faster while one runs.
export function useSessions() {
  return useQuery({
    queryKey: queryKeys.sessions,
    queryFn: async () => {
      const { data, error } = await api.GET("/sessions");
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    refetchInterval: (query) => (query.state.data?.some((s) => s.running) ? 2000 : 10000),
  });
}

// Hides a session from the list; the API refuses (409) while it runs.
export function useArchiveSession() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (id: string) => {
      const { error } = await api.POST("/sessions/{session_id}/archive", { params: { path: { session_id: id } } });
      if (error) throw new Error(errorMessage(error));
    },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: queryKeys.sessions, exact: true }),
  });
}

export function useSession(id: string) {
  return useQuery({
    queryKey: queryKeys.session(id),
    queryFn: async () => {
      const { data, error } = await api.GET("/sessions/{session_id}", {
        params: { path: { session_id: id } },
      });
      if (error) throw new Error(errorMessage(error));
      return data;
    },
  });
}

// The chat's background tasks (ADR-055); polled while one runs. When one ends, the session is refetched so the
// chat sees (and attaches to) the run that brings its result to the agent.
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
        void queryClient.invalidateQueries({ queryKey: queryKeys.sessions, exact: true });
      }
      return data;
    },
    refetchInterval: (query) => (query.state.data?.some((t) => t.status === "running") ? 2000 : false),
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

// Makes a chat; given an agent's id, the chat runs as that agent from its first message (ADR-059).
export function useCreateSession() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (agentId?: string) => {
      const { data, error } = await api.POST("/sessions", { body: agentId ? { agent_id: agentId } : {} });
      if (error) throw new Error(errorMessage(error));
      return data;
    },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: queryKeys.sessions }),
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

// Switches a session's model, thinking level or always-allowed tools; the cached session keeps its transcript and takes the change.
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
      // Refetched too: a switch adds a notice to the transcript, which the PATCH response doesn't carry.
      return Promise.all([
        queryClient.invalidateQueries({ queryKey: queryKeys.session(id) }),
        queryClient.invalidateQueries({ queryKey: queryKeys.sessions, exact: true }),
      ]);
    },
  });
}

// Skills on the shared shelf; the API rescans on every request, so refetch on each mount and window focus.
export function useSkills() {
  return useQuery({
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
      query.state.data?.some((s) => s.last_fire?.run_status === "queued" || s.last_fire?.run_status === "running")
        ? 3000
        : 15000,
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
export type BranchRequest = { keep: number; prompt?: { content: string; images: { data: string }[] } };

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
    // The sidebar lists the new chat, and the source lists it under the message it came from.
    onSuccess: () =>
      Promise.all([
        queryClient.invalidateQueries({ queryKey: queryKeys.sessions, exact: true }),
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
