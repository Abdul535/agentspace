import type { Message } from "@/lib/api/client";
import { textOf } from "@/lib/api/content";

// The model's task list (ADR-042). The server keeps no list: it is the `details.todos` of the latest
// successful `todo` tool result, so a reload, a live run and a replayed stream all read it from the messages.

export type TodoStatus = "pending" | "in_progress" | "completed" | "cancelled";

export type Todo = { content: string; status: TodoStatus };

export type TodoList = {
  /** The latest list that was accepted; empty when none was written or the model cleared it. */
  todos: Todo[];
  /** Why the model's latest update was refused (too many items, text too long); null when it was accepted. */
  refused: string | null;
};

const statuses = new Set<unknown>(["pending", "in_progress", "completed", "cancelled"]);

// `details` is untyped JSON from the server, so anything that isn't a well-formed item is dropped.
function parseTodos(details: unknown): Todo[] {
  const todos = (details as { todos?: unknown } | null | undefined)?.todos;
  if (!Array.isArray(todos)) return [];
  return todos.flatMap((item: unknown) => {
    if (typeof item !== "object" || item === null) return [];
    const { content, status } = item as Record<string, unknown>;
    if (typeof content !== "string" || !content || !statuses.has(status)) return [];
    return [{ content, status: status as TodoStatus }];
  });
}

// The readable part of the loop's "Invalid arguments" text: Pydantic indents each reason by two spaces
// and ends it with "[type=...]", e.g. "  List should have at most 20 items after validation, not 21 [type=too_long".
function refusalReason(text: string): string {
  const reason = /^ {2}(?! )(.+?)(?: \[type=.*)?$/m.exec(text)?.[1];
  return reason ?? "The update was refused.";
}

/** The session's current task list, from the transcript plus whatever the running reply has added. */
export function todoList(messages: Message[]): TodoList {
  let todos: Todo[] = [];
  let refused: string | null = null;
  for (const message of messages) {
    if (message.role !== "tool_result" || message.tool_name !== "todo") continue;
    if (message.is_error) {
      refused = refusalReason(textOf(message.content));
      continue;
    }
    todos = parseTodos(message.details);
    refused = null;
  }
  return { todos, refused };
}

/** The item the agent is on: the one in progress, else the next pending one. */
export function currentTodo(todos: Todo[]): Todo | undefined {
  return todos.find((t) => t.status === "in_progress") ?? todos.find((t) => t.status === "pending");
}
