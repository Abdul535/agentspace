import type { components } from "./schema";

/** An image block in a user message or tool result: its stored copy's `id` (ADR-077), or, in a message saved before
 * that or not saved yet, its bytes inline as base64 (ADR-015). */
export type ImageContent = components["schemas"]["ImageContent"];
type UserContent = components["schemas"]["UserContent"];

// A user message is a plain string (text only, and every message from before images) or a list of blocks.
type Content = string | UserContent[];

/** The text of a message's content, without its images. */
export function textOf(content: Content): string {
  if (typeof content === "string") return content;
  return content.flatMap((block) => (block.type === "text" ? [block.text] : [])).join("");
}

/** The image blocks of a message's content, in order. */
export function imagesOf(content: Content): ImageContent[] {
  if (typeof content === "string") return [];
  return content.filter((block): block is ImageContent => block.type === "image");
}

/** An image block's inline bytes as a `data:` URL an `<img>` can show; a stored image shows through `useImageSrc`. */
export function imageSrc(image: ImageContent): string {
  return `data:${image.mime_type};base64,${image.data ?? ""}`;
}

/** An image block as a prompt sends it again (an edit resent in a branch): its stored copy's id, or its bytes. */
export function resendable(image: ImageContent): components["schemas"]["ImageInput"] {
  return image.id ? { id: image.id } : { data: imageSrc(image) };
}

/** A prompt as typed, with its images as data URLs, shown until the server sends back the saved message. */
export function typedPrompt(text: string, images: string[]): components["schemas"]["UserMessage"] {
  const blocks = images.map((src): ImageContent => {
    const [head, data = ""] = src.split(",", 2);
    return { type: "image", mime_type: head.replace(/^data:/, "").replace(/;.*$/, ""), data };
  });
  return { role: "user", content: blocks.length > 0 ? [{ type: "text", text }, ...blocks] : text };
}

/** A file the model showed the user (ADR-056): a reference to its saved copy, served by `GET /outputs/{id}`. */
export type FileContent = components["schemas"]["FileContent"];

/** The file blocks of a message's content, in order. */
export function filesOf(content: Content): FileContent[] {
  if (typeof content === "string") return [];
  return content.filter((block): block is FileContent => block.type === "file");
}

/** Something the user `@`-mentioned in a prompt (ADR-064), as the server resolved it when it was sent. */
export type MentionContent = components["schemas"]["MentionContent"];

/** The mention blocks of a message's content, in order. */
export function mentionsOf(content: Content): MentionContent[] {
  if (typeof content === "string") return [];
  return content.filter((block): block is MentionContent => block.type === "mention");
}
