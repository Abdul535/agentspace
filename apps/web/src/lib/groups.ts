import type { GroupMember, MemberTurnMessage, Message } from "@/lib/api/client";
import { textOf } from "@/lib/api/content";
import type { ShownMessage } from "@/lib/api/transcript";

// What a group chat's page works out for itself (ADR-110). Who answers a message is decided by the server
// (`groups/turns.py`); the same rules are here only to say it before the message is sent.

/** The fewest and the most agents a group can have: the API's limits. */
export const MIN_MEMBERS = 2;
export const MAX_MEMBERS = 6;

// Handles that call every member.
const EVERYONE = ["all", "everyone"];
// Fenced blocks (to the end when never closed), then inline code: an `@decorator` in code calls nobody.
const CODE = /```[\s\S]*?(?:```|$)|~~~[\s\S]*?(?:~~~|$)|`[^`\n]*`/g;
// An `@handle` that isn't part of a word, an e-mail address, a path or a package name (`@types/node`). The lookahead
// with `\1` never gives back what it matched, so `@types/node` can't match as `@type`.
const MENTION = /(?<![\p{L}\p{N}_.@/+-])@(?=([\p{L}\p{N}_][\p{L}\p{N}_-]*))\1(?!\/[\p{L}\p{N}_])/gu;

// A handle as the server compares it. Up, then down: that also folds "ß" to "ss", as Python's casefold does.
function folded(handle: string): string {
  return handle.normalize("NFKC").toUpperCase().toLowerCase().replace(/[-_]+$/, "");
}

// The handles `text` calls, as they are written there.
function handlesIn(text: string): string[] {
  return [...text.replace(CODE, " ").matchAll(MENTION)].map((match) => match[1]);
}

/** The members `text` calls with `@`, in the group's order; none when it calls nobody the group has. */
export function calledMembers(text: string, members: GroupMember[]): GroupMember[] {
  const handles = new Set(handlesIn(text).map(folded));
  if (EVERYONE.some((handle) => handles.has(handle))) return members;
  return members.filter((member) => handles.has(folded(member.handle)));
}

/**
 * The members a message will get an answer from: those it calls, or all of them. `messages` is the chat so far,
 * `queued` what waits for the current speaker to finish, and `speaking` whether there is one.
 */
export function whoAnswers(
  draft: string,
  { messages, queued, speaking, members }: { messages: Message[]; queued: string[]; speaking: boolean; members: GroupMember[] },
): GroupMember[] {
  const speakers = members.filter((member) => member.can_speak);
  // Prompts nobody has answered yet (the user pressed Stop first) are read along with this one, their mentions too.
  // Whoever speaks now is answering those in the chat already, so only the queued ones are left then.
  const answered = messages.findLastIndex((message) => message.role === "member_turn");
  const open = speaking
    ? []
    : messages.slice(answered + 1).flatMap((m) => (m.role === "user" ? [textOf(m.content)] : []));
  const called = calledMembers([...open, ...queued, draft].join("\n\n"), speakers);
  return called.length > 0 ? called : speakers;
}

/**
 * The first `@name` in the draft that is nobody in the group, a likely typo; null when there is none. `picked` are
 * the files and skills chosen in the `@` menu, which are no names, and a name still being typed isn't wrong yet.
 */
export function unknownHandle(draft: string, members: GroupMember[], picked: string[]): string | null {
  const known = [...EVERYONE, ...members.filter((member) => member.can_speak).map((member) => folded(member.handle))];
  const text = picked.reduce((rest, label) => rest.replaceAll(`@${label}`, " "), draft);
  for (const handle of handlesIn(text)) {
    const name = folded(handle);
    if (known.includes(name)) continue;
    // `@plan.md` typed by hand is a file.
    if (new RegExp(`@${handle}\\.[\\p{L}\\p{N}]`, "u").test(text)) continue;
    if (text.endsWith(`@${handle}`) && known.some((other) => other.startsWith(name))) continue;
    return handle;
  }
  return null;
}

/** Names as a sentence lists them: "Ada", "Ada and Linus", "Ada, Linus and Grace". */
export function nameList(names: string[]): string {
  if (names.length < 2) return names.join("");
  return `${names.slice(0, -1).join(", ")} and ${names.at(-1)}`;
}

/** Whether a reply so far may still turn out to be `(pass)`, however dressed up: not shown as words until it can't. */
export function mayBePass(text: string): boolean {
  const said = text.toLowerCase().replace(/^[\s*_`"']+/, "");
  return "(pass)".startsWith(said) || said.startsWith("(pass)");
}

/** The pause the group is waiting at, by its index in `entries`; null once somebody spoke or pressed Continue. */
export function openPause(entries: ShownMessage[]): number | null {
  for (let i = entries.length - 1; i >= 0; i--) {
    const { message } = entries[i];
    if (message.role === "user" || message.role === "member_turn") return null;
    if (message.role !== "group_event") continue;
    if (message.event === "paused") return i;
    if (message.event === "continued") return null;
  }
  return null;
}

/** What a pause says: "Paused after 10 replies". The count is left out when its start isn't loaded. */
export function pauseText(entries: ShownMessage[], index: number): string {
  const pause = entries[index]?.message;
  const turns: MemberTurnMessage[] = [];
  for (let i = index - 1; i >= 0; i--) {
    const { message } = entries[i];
    if (message.role === "member_turn") turns.push(message);
    // The budget the pause ran out of began at the user's message, or at their last Continue.
    const began = message.role === "user" || (message.role === "group_event" && message.event === "continued");
    if (!began) continue;
    const rounds = new Set(turns.map((turn) => turn.round)).size;
    const replies = turns.filter((turn) => turn.outcome === "said").length;
    const count = pause?.role === "group_event" && pause.reason === "rounds" ? rounds : replies;
    const unit = pause?.role === "group_event" && pause.reason === "rounds" ? "round" : "reply";
    const plural = unit === "reply" ? "replies" : "rounds";
    return `Paused after ${count} ${count === 1 ? unit : plural}`;
  }
  return "Paused";
}
