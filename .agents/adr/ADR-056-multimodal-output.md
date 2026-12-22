# ADR-056 — Multimodal output: `show_file` copies a workspace file into an output the chat shows

- **Status:** Accepted; superseded in part by ADR-086 (§1: with a bucket set, an output's bytes are an object in it and the row keeps its key; object storage is no longer "not built")
- **Date:** 2026-12-14
- **Deciders:** project owner

## Context
ADR-014 step 43. The agent can make a chart with matplotlib in `bash`, write an SVG or render a PDF, but the
user only sees text: "I saved chart.png" and no way to look at it or download it. Images go *in* (ADR-015,
inline base64 in user messages and `read` results), never *out*.

Constraints from earlier decisions:

- **Workspace files move under us.** They live on this server (ADR-033) or in a Daytona sandbox that sleeps
  (ADR-035). Later turns change or delete them, undo puts them back (ADR-050), a branch copies them at a point
  (ADR-054). A card that points at `chart.png` in the workspace would show today's file, not the one the model
  showed, and opening an old chat would wake (and pay for) a sleeping sandbox.
- **Transcripts stay small.** ADR-015 keeps images inline and notes the cost: every `GET /sessions/{id}` and every
  turn carries them. A 20 MB PDF can't go the same way.
- **Users own their data** (ADR-025): another user's file is a 404, not a 403.
- **Our origin is precious.** The web app keeps the Supabase token in the browser. An SVG or HTML file the model
  wrote runs script if the browser renders it as a page on our origin; that is XSS.
- **Export includes outputs** (ADR-043): the HTML export embeds images.

How others do it:

- **opencode** (`core/src/artifact.ts`, `server/src/handlers/artifact.ts`): an artifact is a set of files the tool
  hands over *as bytes*, copied into the artifact store under an id `art_…`; the workspace file can change
  afterwards without touching it. It is served with `content-security-policy: sandbox allow-scripts` and
  `x-content-type-options: nosniff`, so a page runs only in an opaque origin.
- **CompanyOS** (`ui/src/artifacts/frame-policy.ts`): artifact pages render in an `<iframe sandbox>`, from a
  separate content host, so their script can't reach the app's origin.
- **pi** (`ai/src/images.ts`, `durable/src/images/`): image *generation* models (a separate API returning
  `AssistantImages`), and the resize pipeline we already copied in ADR-015. No file outputs.

## Decision
**1. An output is a copy, made when it is shown.** A new table `output_files` holds the bytes (`bytea`) and
`id`, `user_id`, `session_id` (both `ON DELETE CASCADE`), `name`, `mime_type`, `size`, `sha256`, `created_at`.
The copy is immutable: what the user sees is what the model showed, whatever later happens to the workspace file.

- **Changed or deleted later:** the output keeps the bytes it had; the card never changes.
- **Undone** (ADR-050): undo rolls back the workspace, not the outputs; the card stays, like the chat text does.
- **Branched** (ADR-054): the branch copies the messages, and the card's `id` keeps working, because an output is
  looked up by its id and its owner, not by its session. No bytes are copied.
- **Gone** (its session was deleted, which today only happens to a branch whose making failed): the route
  answers 404 and the card says "This file no longer exists".
- Serving never touches the workspace, so an old chat opens without waking its sandbox.

**2. A content block that points at it.** `ai/messages.py` gains

```python
class FileContent(BaseModel):
    type: Literal["file"] = "file"
    id: str          # the output's id
    name: str        # the file name shown and used for downloads
    mime_type: str   # from the bytes, not the name (§4)
    size: int        # bytes
    preview: Literal["image", "svg", "pdf", "text", "html", "none"]
```

and joins `UserContent`, so a tool result holds `[TextContent, FileContent]`. Only the reference is in the
transcript. Every place that walks content blocks keeps working because they pick blocks by type: the wire sends
text and images only, compaction counts text only, and `details` stays free for the tool's own facts.

**3. `show_file(path)` marks a file as an output.** Every run gets it, a subagent's too, the way `task` is added
(ADR-055): it isn't stored on sessions, so chats made before it existed get it as well, and it only reads. It reads the
file through the `Workspace` (so a path outside is refused, and a sleeping sandbox is woken as any tool would),
sniffs it, saves the output, and returns "Shown to the user: chart.png (image/png, 34 KB)." plus the block. The
system prompt tells the model to call it for charts, images and documents instead of pasting them. One file per
call; the model can call it in parallel. A result field any tool could set was the alternative; one tool keeps the
storage port out of every other tool, and MCP tools can still produce files the model then shows.

**4. Type from the bytes; preview only what is safe.** `outputs/sniff.py` decides the MIME type and the preview:

| Bytes look like | `mime_type` | `preview` | Chat shows |
| --- | --- | --- | --- |
| PNG, JPEG, GIF, WebP magic | `image/…` | `image` | the image; full size in a dialog |
| XML whose root is `<svg` | `image/svg+xml` | `svg` | the image through `<img>`, where SVG script never runs |
| `%PDF-` | `application/pdf` | `pdf` | the browser's PDF viewer in a dialog |
| `<!doctype html` / `<html` | `text/html` | `html` | an `<iframe sandbox="">`: no script, opaque origin |
| UTF-8 text, no NUL | by extension: `text/csv`, `text/markdown`, `application/json`, else `text/plain` | `text` | the first 64 KB: CSV as a table, Markdown rendered, else plain |
| anything else | `application/octet-stream` | `none` | a download card |

A `chart.png` that is really a zip is `application/octet-stream` with no preview; a `notes.txt` that is really a
PNG is shown as an image. The name is kept only for the download.

**5. Safe serving.** `GET /outputs/{output_id}` (`api/outputs.py`) answers with the bytes when the output belongs to
the caller, and 404 otherwise, the same for "someone else's" and "doesn't exist". Every answer carries:

- `Content-Type` from §4 (never from the name), `X-Content-Type-Options: nosniff`;
- `Content-Disposition: attachment; filename="…"; filename*=UTF-8''…`, so opening the URL downloads, never renders;
- `Content-Security-Policy: sandbox; default-src 'none'; img-src data:; style-src 'unsafe-inline'`, so even a
  browser that renders it (local mode has no login, so a plain link works) runs no script in our origin;
- `Cache-Control: no-store`: the browser's HTTP cache is keyed by URL, not by who is signed in, so a shared
  computer could show one user's file to the next, and a deleted output would keep loading. The web app keeps
  the bytes in its query cache instead, for as long as the tab shows them.

The web app fetches it with the user's bearer token (`parseAs: "blob"`), as export does, and shows the blob with a
type it picks from `preview`, never "open in a new tab" (a top-level `blob:` page would be our origin).

**6. Limits.** At most 25 MB a file, read with `read_bytes(path, max_bytes=…)` so a 2 GB file is refused from its
size, not after reading it. At most 200 MB of outputs per session: the save takes a transaction advisory lock on
the session, sums, and inserts, so two parallel `show_file` calls can't both squeeze under the cap. Over either is a
tool error that tells the model the limit. An empty file is refused (nothing to show).

**7. The model doesn't see its outputs again.** The tool result says what was shown, in text. A vision model that
wants to check its chart calls `read` on the file (ADR-015), once, instead of every later turn paying ~1,200 tokens
per output. In `to_wire_messages` a file block is simply not sent.

**8. Export.** Markdown writes `[File: chart.png, image/png, 34 KB]`. HTML embeds `image` outputs (not SVG) as
`data:` URLs from the same image budget as ADR-043, and lists the rest by name and size. The route loads the bytes of
the image outputs the transcript references, in one query.

**9. The web app.** An output card under the tool call, outside its fold: a preview where §4 allows, the name, type
and size, a download button and "Open" for the full-size dialog. Designed states: loading (a skeleton the preview's
size), "This file no longer exists" (404), "Couldn't load the preview" with retry (any other failure), and "Too big
to preview" for text over 1 MB, each still offering the download when there is something to download.

**Not built:** images from image-generation models (OpenRouter's `message.images`; needs a catalog flag for image
output and an adapter change, and is a separate step), interactive HTML (scripts on, on a separate content origin as
CompanyOS does), a gallery of a session's outputs, deleting an output, and object storage for the bytes.

## Alternatives considered
- **Point at the workspace file** (`{path}` only) — nothing copied, always current. But "current" is wrong for a
  chat (the card changes or breaks when the file does, undo rewrites history), and showing an old chat wakes its
  sandbox. Rejected.
- **Inline base64 like ADR-015** — no new table or route. But a 25 MB PDF in a message row is sent with every
  `GET /sessions/{id}`, every SSE snapshot and every export, and base64 adds a third. Kept for small images the model
  *reads*, not for outputs.
- **Object storage (S3 / Supabase Storage) with signed URLs** — scales past Postgres and lets the browser load
  `<img src>` directly. One more service and credentials to run; Postgres with a per-session cap is enough at our
  size (`shortcut:` in `outputs/store.py`).
- **Signed URLs instead of fetching with the token** — plain `<img>` and download links. But the URL is a bearer
  secret that leaks into history and logs, and it needs expiry. Fetching a blob with the token, as export already
  does, avoids both.
- **Copy outputs into each branch** (key `(session_id, id)`) — tidier per-session ownership, but copies megabytes on
  every branch for no user-visible gain; lookup by owner already keeps other users out.

## Consequences
- `UserContent` has a third block type; code that walks blocks must pick by type (they all do today).
- Postgres grows by up to 200 MB per busy session. The cap and `sha256` make a later move to object storage (or
  dedupe) a contained change in `outputs/store.py`.
- A session deleted outright takes its outputs with it, so a branch of it shows "no longer exists" cards.
- `Workspace.read_bytes` gains `max_bytes`; `Box` gains `size`.
- The model sees one more tool on every turn: a few hundred prompt tokens, cached after the first turn (ADR-053).
- Every run offers `show_file`, so tests that list a run's tools exactly list it too.
