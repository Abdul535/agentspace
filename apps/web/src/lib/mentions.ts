import type { Mention } from "@/lib/api/client";

/** Something picked in the composer's `@` menu (ADR-064): a workspace file, a skill, or a custom agent. */
export type MentionPick =
  | { kind: "file"; path: string }
  | { kind: "skill"; name: string }
  | { kind: "agent"; id: string; name: string };

/** A member of the group picked in its `@` menu (ADR-110), or all of them. Only its `@handle` in the text counts: the
 * server reads who is called from there, so it leaves no chip and isn't sent as a mention. */
export type MemberPick = { kind: "member"; handle: string; name: string };

/** What a pick is called on its chip and in the text: the file's path, the skill's or agent's name, a member's handle. */
export function pickLabel(pick: MentionPick | MemberPick): string {
  if (pick.kind === "member") return pick.handle;
  return pick.kind === "file" ? pick.path : pick.name;
}

/** The `@label` a pick leaves in the message text. */
export function pickToken(pick: MentionPick | MemberPick): string {
  return `@${pickLabel(pick)}`;
}

/** A stable key for a pick: two picks of the same thing share it. */
export function pickKey(pick: MentionPick | MemberPick): string {
  return pick.kind === "agent" ? `agent:${pick.id}` : `${pick.kind}:${pickLabel(pick)}`;
}

/** The pick as the API takes it in `mentions`. */
export function toMention(pick: MentionPick): Mention {
  if (pick.kind === "file") return { kind: "file", path: pick.path };
  if (pick.kind === "skill") return { kind: "skill", name: pick.name };
  return { kind: "agent", id: pick.id };
}

/**
 * The `@query` being typed at the caret, or null when there is none: an `@` at the start or after whitespace,
 * then no whitespace up to the caret. `start` is the index of the `@`.
 */
export function mentionQueryAt(text: string, caret: number): { start: number; query: string } | null {
  const before = text.slice(0, caret);
  const match = /(^|\s)@([^\s@]*)$/.exec(before);
  if (!match) return null;
  return { start: before.length - match[2].length - 1, query: match[2] };
}

/** `text` with the `@query` at `start..caret` replaced by the pick's token and a space; and where the caret goes. */
export function insertPick(
  text: string,
  start: number,
  caret: number,
  pick: MentionPick | MemberPick,
): { text: string; caret: number } {
  const token = `${pickToken(pick)} `;
  return { text: text.slice(0, start) + token + text.slice(caret), caret: start + token.length };
}

/** The picks whose `@token` is still in the text: deleting the token drops its chip, as removing the chip does. */
export function keepPresent(picks: MentionPick[], text: string): MentionPick[] {
  return picks.filter((pick) => text.includes(pickToken(pick)));
}

/** `text` with the pick's token (and one space after it) taken out, for the chip's remove button. */
export function removeToken(text: string, pick: MentionPick): string {
  const token = pickToken(pick);
  const at = text.indexOf(token);
  if (at === -1) return text;
  const end = text[at + token.length] === " " ? at + token.length + 1 : at + token.length;
  return text.slice(0, at) + text.slice(end);
}

/** The names that match `query` (any case): those starting with it first, then those containing it. */
export function rankByQuery<T>(items: T[], query: string, name: (item: T) => string): T[] {
  const q = query.toLowerCase();
  const starts = items.filter((item) => name(item).toLowerCase().startsWith(q));
  const contains = items.filter((item) => !name(item).toLowerCase().startsWith(q) && name(item).toLowerCase().includes(q));
  return [...starts, ...contains];
}
