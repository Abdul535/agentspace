import { type QueryClient, useQuery } from "@tanstack/react-query";

import { api, errorMessage, statusMessage } from "@/lib/api/client";
import { type ImageContent, imageSrc } from "@/lib/api/content";

// A saved message keeps its images' ids, not their bytes (ADR-077): each is fetched with the user's token from
// `GET /images/{id}` and shown from an object URL, freed when the cache drops it. Older messages carry their images
// inline (ADR-015) and show them as `data:` URLs.

/** The image is gone (its chat was deleted, or it is someone else's): a 404, never worth retrying. */
export class ImageGoneError extends Error {}

/** Query key of one stored image; stored images never change, so it is the id alone. */
export const imageKey = (id: string) => ["image", id] as const;

// The stored image's bytes as an object URL for an <img>.
async function loadImage(id: string): Promise<string> {
  const { data, error, response } = await api.GET("/images/{image_id}", {
    params: { path: { image_id: id } },
    parseAs: "blob",
  });
  if (response.status === 404) throw new ImageGoneError("This image no longer exists.");
  // A proxy or crash answers without our JSON `detail`; then the status code is all there is to say.
  const hasDetail = error !== null && typeof error === "object" && "detail" in error;
  if (!response.ok || !data) throw new Error(hasDetail ? errorMessage(error) : statusMessage(response.status));
  return URL.createObjectURL(data);
}

/** An image block's picture for an <img>: its stored copy once fetched, or its inline bytes at once. */
export function useImageSrc(image: ImageContent) {
  const id = image.id ?? null;
  const stored = useQuery({
    queryKey: imageKey(id ?? ""),
    queryFn: () => loadImage(id ?? ""),
    enabled: id !== null,
    // Immutable once saved: never refetch on focus or mount.
    staleTime: Infinity,
    retry: (count: number, error: Error) => !(error instanceof ImageGoneError) && count < 2,
  });
  if (id === null) return { src: imageSrc(image), loading: false, error: null, retry: null };
  return {
    src: stored.data ?? null,
    loading: stored.isPending,
    error: stored.error,
    // A gone image won't come back; anything else may on another try.
    retry: stored.error && !(stored.error instanceof ImageGoneError) ? () => void stored.refetch() : null,
  };
}

/**
 * Shows the saved copy of a prompt's images from what was pasted, when the copy's ids arrive in place of the bytes,
 * so an image the user just sent never loads again or blinks. `saved` and `sent` are the same images, in order.
 */
export function primeImages(queryClient: QueryClient, saved: ImageContent[], sent: ImageContent[]) {
  if (saved.length !== sent.length) return;
  saved.forEach((image, index) => {
    const typed = sent[index];
    if (!image.id || !typed.data || queryClient.getQueryData(imageKey(image.id))) return;
    queryClient.setQueryData(imageKey(image.id), imageSrc(typed));
  });
}

/** Frees a stored image's object URL once the query cache drops it, so a long session doesn't hold every image. */
export function revokeDroppedImages(queryClient: QueryClient): () => void {
  return queryClient.getQueryCache().subscribe((event) => {
    if (event.type !== "removed" || event.query.queryKey[0] !== "image") return;
    const url = event.query.state.data as string | undefined;
    // A primed image is the `data:` URL it was sent as: nothing to free.
    if (url?.startsWith("blob:")) URL.revokeObjectURL(url);
  });
}
