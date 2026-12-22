import { type QueryClient, useQuery } from "@tanstack/react-query";

import { api, errorMessage, statusMessage } from "@/lib/api/client";
import type { FileContent } from "@/lib/api/content";
import { BUSY_RETRIES, ServerBusyError, transfer } from "@/lib/api/transfers";

/** An output's bytes, plus an object URL typed for its preview; the URL is revoked when the cache drops it. */
export type LoadedOutput = { blob: Blob; url: string; text: string | null };

/** The output is gone (its chat was deleted, or it is someone else's): a 404, never worth retrying. */
export class OutputGoneError extends Error {}

// Text previews read at most this much; bigger text files are download-only (ADR-056 §9).
export const MAX_TEXT_PREVIEW_BYTES = 1024 * 1024;

// The blob's type is ours, picked from the sniffed `preview`, never the server's header alone: an SVG becomes
// `image/svg+xml` for an <img> (where its script never runs), and HTML is read as text for a sandboxed srcdoc.
function blobType(file: FileContent): string {
  if (file.preview === "image" || file.preview === "svg" || file.preview === "pdf") return file.mime_type;
  return "application/octet-stream";
}

/** Query key of one output; outputs never change, so it is the id alone. */
export const outputKey = (id: string) => ["output", id] as const;

async function loadOutput(file: FileContent): Promise<LoadedOutput> {
  const { data, error, response } = await transfer(
    api.GET("/outputs/{output_id}", { params: { path: { output_id: file.id } }, parseAs: "blob" }),
  );
  if (response.status === 404) throw new OutputGoneError("This file no longer exists.");
  // A proxy or crash answers without our JSON `detail`; then the status code is all there is to say.
  const hasDetail = error !== null && typeof error === "object" && "detail" in error;
  if (!response.ok || !data) throw new Error(hasDetail ? errorMessage(error) : statusMessage(response.status));
  const blob = new Blob([data], { type: blobType(file) });
  const readsText = (file.preview === "text" || file.preview === "html") && file.size <= MAX_TEXT_PREVIEW_BYTES;
  return { blob, url: URL.createObjectURL(blob), text: readsText ? await data.text() : null };
}

const options = (file: FileContent) => ({
  queryKey: outputKey(file.id),
  queryFn: () => loadOutput(file),
  // Immutable once saved (ADR-056): never refetch on focus or mount.
  staleTime: Infinity,
  // A busy server is waited out a few times (ADR-086); other failures are tried twice more.
  retry: (count: number, error: Error) =>
    !(error instanceof OutputGoneError) && count < (error instanceof ServerBusyError ? BUSY_RETRIES : 2),
});

/** One output's bytes for its card; `enabled` false for a download-only file until it is asked for. */
export function useOutput(file: FileContent, enabled: boolean) {
  return useQuery({ ...options(file), enabled });
}

/** The output's bytes for a download, from the cache when the card already loaded them. */
export function fetchOutput(client: QueryClient, file: FileContent): Promise<LoadedOutput> {
  return client.fetchQuery(options(file));
}

/** Frees an output's object URL once the query cache drops it, so a long session doesn't hold every file. */
export function revokeDroppedOutputs(client: QueryClient): () => void {
  return client.getQueryCache().subscribe((event) => {
    if (event.type !== "removed" || event.query.queryKey[0] !== "output") return;
    const data = event.query.state.data as LoadedOutput | undefined;
    if (data) URL.revokeObjectURL(data.url);
  });
}
