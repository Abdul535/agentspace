import { type QueryClient, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api, errorMessage, statusMessage } from "@/lib/api/client";
import type { components } from "@/lib/api/schema";
import { BUSY_RETRIES, BUSY_RETRY, ServerBusyError, transfer } from "@/lib/api/transfers";

type Schemas = components["schemas"];
export type FolderListing = Schemas["FolderListing"];
export type WorkspaceEntry = Schemas["WorkspaceEntry"];
export type WorkspaceAway = Schemas["WorkspaceAway"];
export type TurnFileDiff = Schemas["TurnFileDiff"];
/** How a file may be shown, sniffed from its bytes by the server (ADR-056 §4). */
export type FilePreview = Schemas["FileContent"]["preview"];

/** A workspace file's bytes and what the server sniffed about them; the object URL is made for images and PDFs. */
export type LoadedFile = {
  blob: Blob;
  url: string;
  text: string | null;
  preview: FilePreview;
  mimeType: string;
  size: number;
};

/** The sandbox sleeps, or there's no workspace: the panel shows that state instead of an error (ADR-058). */
export class WorkspaceAwayError extends Error {
  constructor(
    readonly status: WorkspaceAway["status"],
    message: string,
  ) {
    super(message);
  }
}

/** The file is over the preview or download cap; `size` says by how much. */
export class FileTooBigError extends Error {
  constructor(
    readonly size: number,
    message: string,
  ) {
    super(message);
  }
}

/** The file or folder isn't there (any more): a 404, never worth retrying. */
export class FileGoneError extends Error {}

// The panel previews up to the server's cap; text is read for display only up to this much.
export const MAX_TEXT_BYTES = 1024 * 1024;
// The most a download fetches (the server's cap, ADR-058).
export const MAX_DOWNLOAD_BYTES = 25 * 1024 * 1024;

// Tools that only read; any other tool may have changed files. The same list as the server's undo (ADR-050).
const READ_ONLY_TOOLS = new Set(["read", "ls", "grep", "find", "todo", "web_fetch", "web_search", "tool_search"]);

/** Whether a finished tool call may have changed the workspace, so the panel should look again. */
export function mayHaveWritten(toolName: string): boolean {
  return !READ_ONLY_TOOLS.has(toolName);
}

// Not under ["sessions", id]: switching agents invalidates that whole root, and every viewed file would be read again.
export const filesKeys = {
  all: (sessionId: string) => ["files", sessionId] as const,
  folder: (sessionId: string, path: string) => ["files", sessionId, "folder", path] as const,
  content: (sessionId: string, path: string) => ["files", sessionId, "content", path] as const,
  diff: (sessionId: string, snapshotId: string, path: string) => ["files", sessionId, "diff", snapshotId, path] as const,
  search: (sessionId: string, query: string) => ["files", sessionId, "search", query] as const,
};

// Typed errors are answers, not hiccups: retrying them only delays the state the panel should show. A busy server is
// waited out a few times (ADR-086).
const retry = (count: number, error: Error) =>
  !(error instanceof WorkspaceAwayError || error instanceof FileTooBigError || error instanceof FileGoneError) &&
  count < (error instanceof ServerBusyError ? BUSY_RETRIES : 2);

/** One folder of the session's workspace, or why there's nothing to list (asleep, empty). */
export function useFolder(sessionId: string, path: string, enabled = true) {
  return useQuery({
    queryKey: filesKeys.folder(sessionId, path),
    queryFn: async () => {
      const { data, error, response } = await api.GET("/sessions/{session_id}/files", {
        params: { path: { session_id: sessionId }, query: { path } },
      });
      if (response.status === 404 && path !== ".") throw new FileGoneError(errorMessage(error));
      if (error || !data) throw new Error(errorMessage(error));
      return data;
    },
    enabled,
    // The agent changes files under the same key: always look again when asked (focus, a run's event).
    staleTime: 0,
    retry,
  });
}

/** Workspace files whose path contains `query`, for the `@` picker (ADR-064); asleep or empty says so instead. */
export function useFileSearch(sessionId: string, query: string, enabled: boolean) {
  return useQuery({
    queryKey: filesKeys.search(sessionId, query),
    queryFn: async ({ signal }) => {
      const { data, error } = await api.GET("/sessions/{session_id}/files/search", {
        params: { path: { session_id: sessionId }, query: { q: query } },
        signal,
      });
      if (error || !data) throw new Error(errorMessage(error));
      return data;
    },
    enabled,
    // Keeps the last matches on screen while the next keystroke's search runs, so the list never blanks.
    placeholderData: (previous) => previous,
    staleTime: 10_000,
    retry: 1,
  });
}

// The detail of a refusal with a code (409 asleep/empty, 413 too big), or null.
function refusalOf(error: unknown): { code?: string; message?: string; size?: number } | null {
  if (!error || typeof error !== "object" || !("detail" in error)) return null;
  const detail = (error as { detail: unknown }).detail;
  return detail && typeof detail === "object" ? (detail as { code?: string; message?: string; size?: number }) : null;
}

async function loadFile(sessionId: string, path: string, download: boolean): Promise<LoadedFile> {
  const { data, error, response } = await transfer(
    api.GET("/sessions/{session_id}/files/content", {
      params: { path: { session_id: sessionId }, query: { path, download } },
      parseAs: "blob",
    }),
  );
  const refusal = refusalOf(error);
  const away = refusal?.code;
  if (response.status === 409 && (away === "asleep" || away === "empty" || away === "no_key")) {
    throw new WorkspaceAwayError(away, refusal?.message ?? "");
  }
  if (response.status === 413) throw new FileTooBigError(refusal?.size ?? 0, refusal?.message ?? errorMessage(error));
  if (response.status === 404) throw new FileGoneError(errorMessage(error));
  // A proxy or crash answers without our JSON `detail`; then the status code is all there is to say.
  const hasDetail = error !== null && typeof error === "object" && "detail" in error;
  if (!response.ok || !data) throw new Error(hasDetail ? errorMessage(error) : statusMessage(response.status));
  const preview = (response.headers.get("X-File-Preview") ?? "none") as FilePreview;
  const mimeType = response.headers.get("Content-Type")?.split(";")[0] ?? "application/octet-stream";
  // The blob's type is ours, from the sniffed preview: only images and PDFs get a renderable type (ADR-056 §5).
  const renderable = preview === "image" || preview === "svg" || preview === "pdf";
  const blob = new Blob([data], { type: renderable ? mimeType : "application/octet-stream" });
  const readsText = (preview === "text" || preview === "html") && blob.size <= MAX_TEXT_BYTES;
  return {
    blob,
    url: renderable ? URL.createObjectURL(blob) : "",
    text: readsText ? await data.text() : null,
    preview,
    mimeType,
    size: blob.size,
  };
}

/** A workspace file for the viewer, up to the preview cap. */
export function useFileContent(sessionId: string, path: string) {
  return useQuery({
    queryKey: filesKeys.content(sessionId, path),
    queryFn: () => loadFile(sessionId, path, false),
    staleTime: 0,
    retry,
  });
}

/** Saves a workspace file through the browser, up to the download cap; never opened as a page (ADR-056 §5). */
export function useDownloadFile(sessionId: string) {
  return useMutation({
    ...BUSY_RETRY,
    mutationFn: async (path: string) => {
      const file = await loadFile(sessionId, path, true);
      const url = URL.createObjectURL(file.blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = path.split("/").pop() || "file";
      link.click();
      // After the click has handed the bytes to the download; revoking at once can cancel it in some browsers.
      setTimeout(() => URL.revokeObjectURL(url), 10_000);
      if (file.url) URL.revokeObjectURL(file.url);
    },
  });
}

/** How one turn changed one file (ADR-050 trees), or why it can't be read now (asleep). */
export function useTurnDiff(sessionId: string, snapshotId: string, path: string) {
  return useQuery({
    queryKey: filesKeys.diff(sessionId, snapshotId, path),
    queryFn: async () => {
      const { data, error, response } = await api.GET("/sessions/{session_id}/snapshots/{snapshot_id}/diff", {
        params: { path: { session_id: sessionId, snapshot_id: snapshotId }, query: { path } },
      });
      if (response.status === 404) throw new FileGoneError(errorMessage(error));
      if (error || !data) throw new Error(errorMessage(error));
      return data;
    },
    // A turn's trees never change once it ended; only an asleep answer is worth asking again (after a wake).
    staleTime: Infinity,
    retry,
  });
}

/** Wakes the session's sleeping sandbox, then reloads whatever the panel shows. */
export function useWakeWorkspace(sessionId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async () => {
      const { data, error } = await api.POST("/sessions/{session_id}/workspace/wake", {
        params: { path: { session_id: sessionId } },
      });
      if (error || !data) throw new Error(errorMessage(error));
      return data;
    },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: filesKeys.all(sessionId) }),
  });
}

/** Tells the panel the workspace may have changed: refetches only what is on screen. */
export function refreshFiles(client: QueryClient, sessionId: string): Promise<void> {
  // Diffs are of fixed trees, except one that came back asleep; those refetch on their own after a wake.
  return client.invalidateQueries({
    queryKey: filesKeys.all(sessionId),
    predicate: (query) => query.queryKey[2] !== "diff",
  });
}

/** Revokes a viewed file's object URL once its query drops it or a refetch replaces it. */
export function revokeStaleFileUrls(client: QueryClient): () => void {
  const urls = new Map<string, string>();
  return client.getQueryCache().subscribe((event) => {
    const key = event.query.queryKey;
    if (key[0] !== "files" || key[2] !== "content") return;
    const hash = event.query.queryHash;
    const current = (event.query.state.data as LoadedFile | undefined)?.url;
    const previous = urls.get(hash);
    if (event.type === "removed") {
      if (previous) URL.revokeObjectURL(previous);
      urls.delete(hash);
      return;
    }
    if (event.type !== "updated" || current === previous) return;
    // The viewer re-renders with the new URL in the same tick; an image already drawn stays drawn.
    if (previous) URL.revokeObjectURL(previous);
    if (current) urls.set(hash, current);
    else urls.delete(hash);
  });
}
