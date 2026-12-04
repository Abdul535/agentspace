"use client";

import { CircleAlert, Loader2, Plus, Trash2 } from "lucide-react";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Skeleton } from "@/components/ui/skeleton";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { type Todo, useCreateTodo, useDeleteTodo, useTodos, useUpdateTodo } from "@/lib/api/quicktest";
import { cn } from "@/lib/utils";

// The todo section: add form, the list with tick and delete, and its loading, empty and error states.
export function Todos() {
  const todos = useTodos();
  const create = useCreateTodo();
  const [title, setTitle] = useState("");
  const blank = title.trim() === "";

  function submit(e: React.FormEvent) {
    e.preventDefault();
    if (blank || create.isPending) return;
    create.mutate(title, { onSuccess: () => setTitle("") });
  }

  return (
    <section className="flex flex-col gap-3">
      <h2 className="text-sm font-semibold">Todos</h2>
      <form onSubmit={submit} className="flex gap-2">
        <Input
          value={title}
          onChange={(e) => setTitle(e.target.value)}
          placeholder="What needs doing?"
          aria-label="New todo"
          maxLength={200}
        />
        <Tooltip>
          {/* A disabled button gets no pointer events, so the tooltip hangs on a wrapper. */}
          <TooltipTrigger asChild>
            <span tabIndex={blank ? 0 : -1}>
              <Button type="submit" disabled={blank || create.isPending}>
                {create.isPending ? <Loader2 className="animate-spin" /> : <Plus />}
                Add
              </Button>
            </span>
          </TooltipTrigger>
          {blank && <TooltipContent>Type a title first</TooltipContent>}
        </Tooltip>
      </form>
      {create.isError && <ErrorLine message={`Couldn't add it: ${create.error.message}`} />}

      {todos.isPending && <Skeleton className="h-24 w-full" />}
      {todos.isError && <ErrorLine message={`Can't load todos: ${todos.error.message}`} />}
      {todos.data?.length === 0 && (
        <p className="border border-dashed p-4 text-center text-sm text-muted-foreground">
          No todos yet. Add one above.
        </p>
      )}
      {!!todos.data?.length && (
        <ul className="flex flex-col border bg-card">
          {todos.data.map((todo) => (
            <TodoRow key={todo.id} todo={todo} />
          ))}
        </ul>
      )}
    </section>
  );
}

// One todo: a checkbox to tick it off, its title, and delete.
function TodoRow({ todo }: { todo: Todo }) {
  const update = useUpdateTodo();
  const remove = useDeleteTodo();
  const busy = update.isPending || remove.isPending;
  const error = update.error ?? remove.error;

  return (
    <li className="flex flex-col gap-1 border-b px-3 py-2 last:border-b-0">
      <div className="flex items-center gap-3">
        <input
          type="checkbox"
          checked={todo.done}
          disabled={busy}
          onChange={(e) => update.mutate({ id: todo.id, done: e.target.checked })}
          aria-label={todo.done ? `Mark "${todo.title}" not done` : `Mark "${todo.title}" done`}
          className="size-4 accent-primary"
        />
        <span className={cn("min-w-0 flex-1 truncate text-sm", todo.done && "text-muted-foreground line-through")}>
          {todo.title}
        </span>
        {busy && <Loader2 aria-label="Saving" className="size-3.5 animate-spin text-muted-foreground" />}
        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              variant="ghost"
              size="icon-sm"
              disabled={busy}
              onClick={() => remove.mutate(todo.id)}
              aria-label={`Delete "${todo.title}"`}
            >
              <Trash2 />
            </Button>
          </TooltipTrigger>
          <TooltipContent>Delete</TooltipContent>
        </Tooltip>
      </div>
      {error && <ErrorLine message={error.message} />}
    </li>
  );
}

// A one-line error with an icon.
function ErrorLine({ message }: { message: string }) {
  return (
    <p className="flex items-center gap-2 text-sm text-destructive">
      <CircleAlert className="size-4 shrink-0" />
      {message}
    </p>
  );
}
