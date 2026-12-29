import type {
  ApprovalRequest,
  AssistantMessage,
  MemberTurnMessage,
  Message,
  ToolCall,
  ToolResultMessage,
} from "@/lib/api/client";
import { filesOf } from "@/lib/api/content";
import type { ShownMessage } from "@/lib/api/transcript";

// How the chat groups what the agent did (ADR-105): tool calls in a row, across messages, are one fold. Pure, so the
// message list only draws what this decides.

/** One piece of an assistant reply: a text, a thought or a tool call. */
export type ReplyBlock = AssistantMessage["content"][number];

/** A piece of a reply with its place. `last` marks the reply's last shown piece, which carries the reply's actions. */
export type PlacedBlock = { key: string; entry: ShownMessage; block: ReplyBlock; last: boolean };

/** What the chat draws, top to bottom. `marks` are the places in the transcript first shown by this item. */
export type ChatItem = { key: string; marks: number[] } & (
  | { kind: "message"; entry: ShownMessage; index: number }
  // `joined`: a further piece of the reply just above, so it sits closer to it.
  | (PlacedBlock & { kind: "block"; joined: boolean })
  | { kind: "steps"; steps: PlacedBlock[]; calls: ToolCall[]; joined: boolean }
  // Members of a group who had nothing to add, one after another (ADR-110): one quiet line.
  | { kind: "passes"; turns: MemberTurnMessage[] }
  | { kind: "after"; seq: number }
);

/** Whether a reply is drawn piece by piece; a stopped, failed or retried one is a single note instead. */
function hasPieces(message: Message): message is AssistantMessage {
  return message.role === "assistant" && !message.retried && !["error", "aborted"].includes(message.stop_reason);
}

/** Whether a piece shows anything: encrypted-only reasoning and blank text don't, so they never split a group. */
function isShown(block: ReplyBlock): boolean {
  if (block.type === "thinking") return block.thinking.trim() !== "";
  return block.type !== "text" || block.text.trim() !== "";
}

/**
 * Whether a call keeps a card of its own because the user must see or act on it without opening a fold: its open
 * question (ADR-039), a subagent (ADR-052), a file shown to the user (ADR-056), a memory that changed (ADR-065).
 */
function standsAlone(call: ToolCall, result: ToolResultMessage | undefined, question: ApprovalRequest | null): boolean {
  if (call.name === "subagent" || question?.tool_call_id === call.id) return true;
  if (!result) return false;
  const memory = result.details?.memory as { content?: string } | undefined;
  return filesOf(result.content).length > 0 || Boolean(memory?.content);
}

/**
 * The transcript as the items to draw. Tool calls with nothing shown between them become one `steps` item, along with
 * the thoughts between them; a reply's text, a card of its own, a divider or anything placed after a message
 * (`hasAfter`) ends it. Thoughts not followed by a call show on their own, as they do in a reply without tools.
 */
export function chatItems(
  entries: ShownMessage[],
  results: Map<string, ToolResultMessage>,
  question: ApprovalRequest | null,
  hasAfter: (seq: number) => boolean,
): ChatItem[] {
  const items: ChatItem[] = [];
  const marked = new Set<number>();
  let open: PlacedBlock[] = [];

  // The places of these pieces that nothing above has shown yet.
  const mark = (pieces: PlacedBlock[]): number[] => {
    const fresh = [...new Set(pieces.map((piece) => piece.entry.seq))].filter((seq) => !marked.has(seq));
    for (const seq of fresh) marked.add(seq);
    return fresh;
  };
  const addBlock = (piece: PlacedBlock) => {
    const joined = marked.has(piece.entry.seq);
    items.push({ kind: "block", ...piece, joined, marks: mark([piece]) });
  };
  // Ends the group being collected; the thoughts after its last call go below it.
  const close = () => {
    const end = open.findLastIndex((piece) => piece.block.type === "tool_call") + 1;
    const steps = open.slice(0, end);
    const rest = open.slice(end);
    open = [];
    if (steps.length > 0) {
      const calls = steps.flatMap(({ block }) => (block.type === "tool_call" ? [block] : []));
      const joined = marked.has(steps[0].entry.seq);
      items.push({ kind: "steps", key: `steps-${calls[0].id}`, steps, calls, joined, marks: mark(steps) });
    }
    rest.forEach(addBlock);
  };

  entries.forEach((entry, index) => {
    const { seq, message } = entry;
    if (hasPieces(message)) {
      const shown = message.content.filter(isShown);
      shown.forEach((block, i) => {
        const piece = { key: `${seq}-${i}`, entry, block, last: i === shown.length - 1 };
        const alone = block.type === "tool_call" && standsAlone(block, results.get(block.id), question);
        if (block.type !== "text" && !alone) {
          open.push(piece);
          return;
        }
        close();
        addBlock(piece);
      });
    } else if (message.role !== "tool_result") {
      // A tool's result shows inside its call; every other message is an item of its own.
      close();
      marked.add(seq);
      if (message.role === "member_turn" && message.outcome === "passed") {
        const before = items.at(-1);
        if (before?.kind === "passes") {
          before.turns.push(message);
          before.marks.push(seq);
        } else {
          items.push({ kind: "passes", key: `passes-${seq}`, turns: [message], marks: [seq] });
        }
        return;
      }
      items.push({ kind: "message", key: `${seq}`, entry, index, marks: [seq] });
    }
    if (hasAfter(seq)) {
      close();
      items.push({ kind: "after", key: `after-${seq}`, seq, marks: [] });
    }
  });
  close();
  return items;
}
