import type { CommandInfo } from "@/lib/api/client";

// The server's rule for what counts as a command (ADR-044 §4): a slash at the very start, then a template
// name or `skill:<name>`, then whitespace or the end. The server decides; this only says when to ask it.
const COMMAND = /^\/([a-z0-9][a-z0-9-]*|skill:\S+)(\s|$)/;

// Template names as the API accepts them: lowercase letters, digits and single hyphens.
export const TEMPLATE_NAME = /^[a-z0-9]+(-[a-z0-9]+)*$/;
export const MAX_TEMPLATE_NAME = 32;

/** Whether sending this text should expand a command first. */
export function looksLikeCommand(text: string): boolean {
  return COMMAND.test(text);
}

/** What the user has typed of a command name while the `/` menu should be open, or null when it shouldn't. */
export function menuQuery(text: string): string | null {
  const match = /^\/(\S*)$/.exec(text);
  return match ? match[1] : null;
}

/** The commands matching what's typed: names that start with it first, then names that contain it. */
export function filterCommands(commands: CommandInfo[], query: string): CommandInfo[] {
  const q = query.toLowerCase();
  const starts = commands.filter((c) => c.name.startsWith(q));
  const contains = commands.filter((c) => !c.name.startsWith(q) && c.name.includes(q));
  return [...starts, ...contains];
}
