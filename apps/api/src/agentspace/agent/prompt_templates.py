"""Slash commands (ADR-044): spot `/name args` in a prompt, split the args, and expand a template or a skill.

Pure functions: the API route looks the template or skill up and hands its text here.
"""

import re
from dataclasses import dataclass
from xml.sax.saxutils import quoteattr

from agentspace.agent.skills import Skill

TEMPLATE_NAME_PATTERN = r"^[a-z0-9]+(-[a-z0-9]+)*$"
"""A template's name: lowercase letters, digits and single hyphens, as skill names (ADR-016). No `:`."""
MAX_NAME_LENGTH = 32
SKILL_PREFIX = "skill:"

# A slash at the very start, then a template name or `skill:<name>`, then whitespace or the end (§4).
COMMAND = re.compile(r"^/([a-z0-9][a-z0-9-]*|skill:\S+)(?:\s+([\s\S]*))?$")

# One pass over the body finds every placeholder; the alternation order matters: `\$` first, so it never starts one.
PLACEHOLDER = re.compile(r"\\\$|\$\{(\d+|ARGUMENTS|@):-([^}]*)\}|\$(ARGUMENTS|@|\d+)")
ALL_ARGS = ("ARGUMENTS", "@")


def parse_command(text: str) -> tuple[str, str] | None:
    """`(name, args)` when the text is a slash command, else None. `name` keeps any `skill:` prefix."""
    match = COMMAND.match(text)
    if match is None:
        return None
    return match.group(1), (match.group(2) or "").rstrip()


def parse_args(text: str) -> list[str]:
    """Split arguments bash-style, as pi's `parseCommandArgs`: spaces separate, quotes group words.

    A quote only opens at the start of a word (so `don't` stays one word); an unclosed one is kept as text.
    """
    args: list[str] = []
    current = ""
    started = False
    quote: str | None = None
    quote_start = 0
    i = 0
    while i < len(text):
        char = text[i]
        if quote:
            if char == "\\" and text[i + 1 : i + 2] == quote:
                current += quote
                i += 1
            elif char == quote:
                quote = None
            else:
                current += char
        elif char in "\"'" and not started:
            quote, quote_start, started = char, i, True
        elif char.isspace():
            if started:
                args.append(current)
                current, started = "", False
        else:
            current += char
            started = True
        if quote and i == len(text) - 1:
            # Unclosed: read it again from the quote, this time as a plain character.
            quote, current = None, text[quote_start]
            i = quote_start
        i += 1
    if started:
        args.append(current)
    return args


@dataclass(frozen=True)
class Placeholders:
    """What a body asks for: its required and optional positions, and whether it shows every argument."""

    required: int
    """The highest position without a default; every position up to it must be typed."""
    highest: int
    """The highest position used at all, default or not; extra arguments go into it."""
    optional: frozenset[int]
    all_args: bool


def placeholders(body: str) -> Placeholders:
    """The placeholders a template body uses."""
    required, highest, optional, all_args = 0, 0, set[int](), False
    for match in PLACEHOLDER.finditer(body):
        default_target, _, simple = match.groups()
        target = default_target or simple
        if target is None:  # an escaped `\$`
            continue
        if target in ALL_ARGS:
            all_args = True
            continue
        position = int(target)
        highest = max(highest, position)
        if default_target:
            optional.add(position)
        else:
            required = max(required, position)
    return Placeholders(required, highest, frozenset(optional - set(range(1, required + 1))), all_args)


def argument_hint(body: str) -> str:
    """How to call a template, e.g. `<1> [2]`: `<n>` must be typed, `[n]` has a default, `[text]` takes anything."""
    found = placeholders(body)
    parts = [f"<{n}>" if n <= found.required else f"[{n}]" for n in range(1, found.highest + 1)]
    if found.all_args:
        parts.append("[more]" if parts else "[text]")
    return " ".join(parts)


class MissingArgumentsError(ValueError):
    """The command needs more arguments than were typed; nothing should be sent."""

    def __init__(self, needed: int, given: int, usage: str) -> None:
        super().__init__(f"needs {needed} argument{'s' if needed != 1 else ''}, got {given}. Usage: {usage}")
        self.needed, self.given, self.usage = needed, given, usage


class ExpansionTooLongError(ValueError):
    """The expanded prompt would pass the cap; raised as soon as it does, before it is built in full."""

    def __init__(self, max_chars: int) -> None:
        super().__init__(f"expands past {max_chars:,} characters")
        self.max_chars = max_chars


def expand_template(body: str, raw_args: str, max_chars: int) -> str:
    """The body with its placeholders filled from the typed arguments (ADR-044 §3), at most `max_chars` long.

    Raises `MissingArgumentsError` when a placeholder without a default has no argument, and
    `ExpansionTooLongError` once the result passes `max_chars`: a body that repeats `$ARGUMENTS` thousands of
    times must not build hundreds of megabytes before anything checks the size.
    """
    raw_args = raw_args.strip()
    args = parse_args(raw_args)
    found = placeholders(body)
    if len(args) < found.required:
        raise MissingArgumentsError(found.required, len(args), argument_hint(body))
    if found.highest == 0 and not found.all_args:
        # No placeholder at all: what was typed is added as extra context (opencode).
        body = body.replace("\\$", "$")
        text = f"{body}\n\n{raw_args}" if raw_args else body
        if len(text) > max_chars:
            raise ExpansionTooLongError(max_chars)
        return text
    # Leftover arguments join the last placeholder, unless `$ARGUMENTS` already shows them (opencode).
    spill = not found.all_args and len(args) > found.highest
    # The body's text outside its placeholders is spent first; each value filled in spends the rest.
    budget = [max_chars - len(PLACEHOLDER.sub("", body))]

    def fill(match: re.Match[str]) -> str:
        """One placeholder's text; called once per match, so argument text is never expanded again."""
        default_target, default, simple = match.groups()
        target = default_target or simple
        if target is None:
            return "$"
        if target in ALL_ARGS:
            value = raw_args
        else:
            position = int(target)
            value = (
                " ".join(args[position - 1 :])
                if spill and position == found.highest
                else (args[position - 1] if position <= len(args) else "")
            )
        text = value if value or default_target is None else default
        budget[0] -= len(text)
        if budget[0] < 0:
            raise ExpansionTooLongError(max_chars)
        return text

    return PLACEHOLDER.sub(fill, body)


def expand_skill(skill: Skill, body: str, raw_args: str) -> str:
    """A skill's instructions as a `<skill>` block, then what was typed after it (pi's `/skill:name`)."""
    block = (
        f"<skill name={quoteattr(skill.name)} location={quoteattr(str(skill.file_path))}>\n"
        f"References are relative to {skill.base_dir}.\n\n{body.strip()}\n</skill>"
    )
    raw_args = raw_args.strip()
    return f"{block}\n\n{raw_args}" if raw_args else block
