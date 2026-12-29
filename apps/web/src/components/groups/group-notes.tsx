"use client";

import { ArrowLeft, PauseCircle, RotateCw, Users } from "lucide-react";
import Link from "next/link";
import type { ReactNode } from "react";

import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { GroupEventMessage, GroupMember, Message } from "@/lib/api/client";
import { calledMembers, MIN_MEMBERS, nameList, unknownHandle, whoAnswers } from "@/lib/groups";

// A line above the message box saying where the group stands, with what to do about it.
function Note({ icon, children, action }: { icon: ReactNode; children: ReactNode; action?: ReactNode }) {
  return (
    <div className="mb-3 flex items-center justify-between gap-3 border px-3 py-2 text-sm">
      <span className="flex items-center gap-2 text-pretty text-muted-foreground">
        {icon}
        <span>{children}</span>
      </span>
      {action}
    </div>
  );
}

/** Somebody still has to speak: the group paused itself, or was stopped or cut off. Continue picks it up. */
export function ContinueNote({
  pause,
  text,
  onContinue,
}: {
  /** The pause the group waits at; null when it was stopped or cut off instead. */
  pause: GroupEventMessage | null;
  /** What the pause says, e.g. "Paused after 10 replies". */
  text: string;
  onContinue: () => void;
}) {
  const waiting = pause?.waiting ?? [];
  return (
    <Note
      icon={<PauseCircle className="size-4 shrink-0" strokeWidth={1.75} aria-hidden />}
      action={
        <Button size="sm" variant="outline" className="shrink-0" onClick={onContinue}>
          <RotateCw />
          Continue
        </Button>
      }
    >
      {pause
        ? `${text}, so the agents don't talk on without you.${waiting.length > 0 ? ` ${nameList(waiting)} would speak next.` : ""}`
        : "The agents stopped before everyone had answered."}
    </Note>
  );
}

/** Too few agents are left to talk: say so, and why when one was deleted, and open the panel that adds one. */
export function TooFewNote({ members, onAdd }: { members: GroupMember[]; onAdd: () => void }) {
  const gone = members.filter((member) => !member.can_speak).map((member) => member.name);
  return (
    <Note
      icon={<Users className="size-4 shrink-0" strokeWidth={1.75} aria-hidden />}
      action={
        <Button size="sm" className="shrink-0" onClick={onAdd}>
          Add an agent
        </Button>
      }
    >
      {gone.length > 0 && `${nameList(gone)} ${gone.length === 1 ? "was" : "were"} deleted from your agents and can't answer. `}
      A group needs at least {MIN_MEMBERS} agents to talk.
    </Note>
  );
}

/** Beside the message box: who will answer what is being typed, which is also how many replies it will cost. */
export function WhoAnswers({
  draft,
  messages,
  members,
  queued,
  picked,
  speaking,
  running,
}: {
  draft: string;
  messages: Message[];
  /** Messages sent while somebody speaks, read together with this one. */
  queued: string[];
  /** Files and skills picked in the `@` menu: they call nobody. */
  picked: string[];
  members: GroupMember[];
  /** Who speaks now; null between turns. */
  speaking: string | null;
  running: boolean;
}) {
  // While they talk an empty box says nothing: "all 3 will answer" would read as being about the talk going on.
  if (running && !draft.trim()) return null;
  const speakers = members.filter((member) => member.can_speak).length;
  const answering = whoAnswers(draft, { messages, queued, speaking: speaking !== null, members });
  const everyone = answering.length === speakers;
  const who = everyone
    ? speakers === 2
      ? "Both agents will answer"
      : `All ${speakers} agents will answer`
    : `${answering.length === 1 ? "Only " : ""}${nameList(answering.map((member) => member.name))} will answer`;
  // A mistyped name calls nobody, so everyone answers: say it before that costs a reply from each.
  const unknown = calledMembers(draft, members).length === 0 ? unknownHandle(draft, members, picked) : null;
  const when = running ? ` once ${speaking ?? "the current reply"} is done` : "";
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span tabIndex={0} className="ml-auto truncate rounded-sm text-xs text-muted-foreground outline-none focus-visible:ring-2 focus-visible:ring-ring">
          <span aria-live="polite">
            {unknown !== null && <span className="text-foreground">No @{unknown} here. </span>}
            {who}
            {when}
          </span>
        </span>
      </TooltipTrigger>
      <TooltipContent side="top" className="max-w-72 text-pretty">
        They answer one after another, and each answer is billed to your key. Type @ to ask only some of them; an agent
        can still call in a teammate.
      </TooltipContent>
    </Tooltip>
  );
}

/** In place of the message box on a member's own chat: what this chat is, and where to write instead. */
export function MemberFooter({ groupId, name }: { groupId: string; name: string }) {
  return (
    <div className="flex items-center justify-between gap-3 border px-3 py-2 text-sm">
      <span className="text-pretty text-muted-foreground">
        This is {name}&apos;s own side of a group chat: what it read and did before each reply. To talk to it, write in
        the group.
      </span>
      <Button size="sm" variant="outline" className="shrink-0" asChild>
        <Link href={`/sessions/${groupId}`}>
          <ArrowLeft />
          Group chat
        </Link>
      </Button>
    </div>
  );
}
