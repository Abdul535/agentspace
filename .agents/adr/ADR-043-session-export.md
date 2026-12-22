# ADR-043 — Session export: a Markdown or HTML file, rendered on the server

- **Status:** Accepted (built 2026-12-14); §4 superseded by ADR-086 (the file is written and sent 100 messages at a time, each batch rendered off the event loop, not built whole in memory)
- **Date:** 2026-12-14
- **Deciders:** project owner

## Context
ADR-014 step 44: the user downloads a session as Markdown or HTML, to keep it,
read it offline or share it. A transcript holds user and assistant text,
thinking, tool calls and results, base64 images (ADR-015), compaction summaries
(ADR-009), notices, per-reply cost (ADR-019) and approval records on tool
results (`details.approval`, ADR-039). Sessions belong to one user (ADR-025).

How pi does it (`coding-agent/src/core/export-html/`): it writes one HTML file
that carries the whole session as base64 JSON in a `<script>` tag, plus
vendored `marked` and `highlight.js`, and renders it in the browser with a
sidebar tree, filters and search. Its JSONL export (`session-export.ts`) is
the raw session entries. Every string goes through `escapeHtml` in the
template's JS.

## Decision

### 1. One route, one renderer
`GET /api/sessions/{id}/export?format=markdown|html` answers with the file as an
attachment. The session is found through the user's `SessionStore`, so another
user's session is the same 404 as a missing one (ADR-025). The renderer is one
pure function, `export_session` in `session/export.py`: session row, messages,
format, whether a run is going and the time in; filename, media type and bytes
out. The route only loads and hands over, so tests reach every rule without a
database.

### 2. What goes in
A header (title, model, provider, created and exported times, total cost with
`≈` when any reply was estimated, ADR-019), the system prompt, then every
message in order:

- **User** text and images.
- **Assistant** text, thinking (labelled; empty encrypted thinking is left
  out), each tool call with its JSON arguments, an error or "stopped" line when
  the reply ended that way, and the reply's cost.
- **Tool results**, marked as errors when they are, with the approval outcome
  when the call was denied or timed out ("Denied by you: <note>").
- **Compaction summaries**, as "Earlier messages were summarized", followed by
  the summary. The messages before it stay in the file: export is for the
  reader, who keeps the whole story (as the chat does).
- **Notices** (model switches), as a muted line.

### 3. What gets cut
- **Tool output** over 20,000 characters keeps its first 20,000, with a line
  saying how much was cut. The same cap applies to tool-call arguments. The
  user's and the model's own words are never cut.
- **Images:** HTML embeds them as `data:` URLs, up to 20 MB of base64 in all;
  later ones become a note. Markdown never embeds them (a `data:` URL wrecks
  most Markdown viewers): each is a note naming its type and size.
- **The whole file** stops at 50 MB: once the next message would pass it, the
  file ends with a note saying how many messages were left out. A transcript
  that big is rare; cutting is better than a failed download.

### 4. Built in memory, off the event loop
The messages are already loaded whole by `GET /sessions/{id}`, so the export
does the same and renders the file in a worker thread (`asyncify`), within the
50 MB cap. Streaming would save memory only for files near the cap; it can come
later behind the same route. `shortcut: in-memory build up to 50 MB, stream
the rendering if exports near the cap become common`.

### 5. Safe HTML
The HTML file is self-contained and runs no script at all:

- Every string from the transcript goes through `html.escape` (quotes too),
  and is shown as preformatted text, not parsed Markdown. No Markdown library
  means no sanitizer to get wrong.
- A `Content-Security-Policy` meta tag (`default-src 'none'; img-src data:;
  style-src 'unsafe-inline'`) blocks scripts, remote loads and forms even if
  something slipped through.
- An image is embedded only when its MIME type is one of the four ADR-015
  allows and its data is plain base64; anything else becomes a note, so a
  crafted `mime_type` can't break out of the `src` attribute.
- Thinking, tool calls and results fold with `<details>`, which needs no JS.
- Light and dark follow the reader's OS, with the Workshop palette (DESIGN.md).

Markdown is text: message text is written as is (it is usually Markdown
already). Tool arguments and output go in fenced code blocks whose fence is
longer than any run of backticks inside, so output can't close its block.

### 6. Filename and a run that is still going
The filename is `<title as a slug>-<YYYY-MM-DD>.md|.html` (ASCII letters,
digits and dashes, at most 60 characters, `session` when the title has none),
sent in `Content-Disposition: attachment`. Export works mid-run: the file holds
what is saved so far and its header says a run was going and the reply in
progress is not in it. An empty session exports a file that says it has no
messages yet; the web app's button is disabled for it, with a tooltip saying
why.

## Alternatives considered
- **pi's way: session JSON plus a JS viewer in the file.** Rich (search,
  filters), but the file runs code built from transcript data, ships ~500 KB
  of libraries, and is harder to prove safe. Ours is static and readable with
  JS off.
- **Render in the browser from the messages it already has.** No new route,
  but the chat only has what it loaded, and the rules would live in
  TypeScript where the API tests can't reach them.
- **Raw JSON export.** Useful for a later "import", not for reading; left out.

## Consequences
- A new route, `api/export.py`, and a new module, `session/export.py`, own all
  of it; the session models are untouched.
- The HTML shows message text as plain text: Markdown formatting (headings,
  lists) is not rendered. Adding a renderer later means adding a sanitizer.
- Branches (step 25) will need the export to pick a branch.
