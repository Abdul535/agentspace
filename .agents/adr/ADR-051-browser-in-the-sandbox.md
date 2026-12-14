# ADR-051 — Browser automation: Chromium in the session's sandbox, driven over JSON lines, elements named by snapshot refs

- **Status:** Accepted (built 2026-12-14)
- **Date:** 2026-12-14
- **Deciders:** project owner

## Context
ADR-014 step 42: a tool that drives a real browser (open, click, type, read, screenshot). A browser runs
any page's JavaScript and keeps cookies, so it must never run on our server. ADR-035 gave every session
its own Daytona sandbox, and ADR-036 can start a long-lived program there and talk to it over
stdin/stdout (`Workspace.spawn`). That is the place for it.

**How the references do it:**
- **CompanyOS** puts Vercel's `agent-browser` CLI and a pinned Playwright Chromium (~150 MB) into its
  sandbox image (`packages/shared/src/sandbox/dockerfile-layer.ts`), on deterministic layers so it is
  downloaded once per version. It never installs a browser during a session: an earlier design that
  did overran the "session ready" window.
- **OpenMausBot** (`server/browser-engine.ts`) also drives `agent-browser`: `open` returns an
  accessibility snapshot with `@eN` refs, then `click`/`fill`/`type`/`select` act on refs. After each
  action the result says what changed. It warns that page text is untrusted, and it fails closed with
  a reason a person can act on.
- **opencode and pi** have no browser tool in their core.

Both references point at elements by **refs from an accessibility snapshot**, not by pixel
coordinates. We do the same, but write the driver ourselves rather than add `agent-browser`.

## Decision
**In one line:** a `browser` tool. Our own small Python driver (`browser/driver.py`) runs Playwright's
headless Chromium inside the session's sandbox, started through `Workspace.spawn` and spoken to in JSON
lines. There is one browser per session, closed after 10 idle minutes. The model names elements by
refs (`e5`) from a snapshot that every action returns. With no sandbox, every call says it needs one.

### 1. How it runs
- `SessionBrowser.act` (`browser/session.py`) spawns `python3 -u -c <bootstrap>` in the sandbox. The
  bootstrap reads one stdin line, which carries **the driver's source as a JSON string**, and runs
  it. So the sandbox always runs the driver of the server talking to it, with no stale copy on its
  disk and nothing to upload or version.
- Then JSON lines: the driver says hello (`ready`, or `missing: playwright|browser` with the error).
  The server sends `{id, action, ...}`, and the driver answers `{id, ok, text, url, title, screenshot?}`
  or `{id, ok: false, kind, error}`.
- It talks over the terminal that stdio MCP servers already use (raw mode, no echo, frames of up to
  32 KB; ADR-036), so nothing about Daytona's adapter changed.

### 2. Installing it: on first use, in the sandbox
- If the hello says something is missing, the server runs one install script through
  `Workspace.exec` (time limit 10 minutes). The script installs Playwright 1.66.0 for the user (and
  retries with `--break-system-packages` when PEP 668 refuses), then `playwright install --only-shell
  chromium` (the ~100 MB headless shell), then the system libraries
  (`install-deps`, with `sudo -n` when not root; a failure there is left to the next launch to report).
  Then it spawns again. The tool card shows "Installing the browser in this session's sandbox (first use
  only, about a minute)…".
- The install lands in the sandbox's home, which survives stop and archive (ADR-035), so it happens
  once per sandbox.
- **Measured on Daytona (2026-12-14): 25–26 s** for the first action, install included (the smoke test,
  twice), and about as long in a real session. PyPI and Playwright's CDN are reachable on Tier 1–2.
  Moving the install into a sandbox snapshot, as CompanyOS does, is the upgrade if that ever hurts. That
  is one `snapshot=` on create, and the driver doesn't change.

### 3. One browser per session, and its lifetime
- `Browsers` (in `Services`) holds one `SessionBrowser` per session id in this process. Nothing starts
  until the first `browser` call. Actions run one at a time, under a lock, and the tool is `sequential`.
- **Closed after 10 idle minutes** (`AGENTSPACE_BROWSER_IDLE_MINUTES`), by a reaper that skips one
  in use, and on shutdown. As a backstop, the driver exits on its own when stdin closes or after 30
  minutes without a request, so a server that crashed leaves no Chromium behind for long. The
  sandbox's 15-minute auto-stop ends it anyway.
- **The sandbox went to sleep**, or the driver died, between actions: the next action starts a fresh
  browser and its answer begins "The browser stopped since the last action … earlier pages and sign-ins
  are gone." If it dies during an action, the action fails and says so (with stderr's last words), and
  the next one starts fresh. Nothing is retried automatically: a click is not safe to repeat.
- If a later run lands on another server (ADR-029), that server starts its own driver. The old one
  closes on its idle timer.

### 4. Actions, and how the model points at elements
- One tool, flat arguments: `action` is one of `open`, `snapshot`, `click`, `type` (with `submit` to
  press Enter), `select`, `press`, `scroll`, `back`, `screenshot` and `close`, plus `url`, `ref`,
  `text`, `key` and `direction`. A missing field is refused before the browser starts. `@e5` and
  `[ref=e5]` are accepted as `e5`, and a bare host gets `https://`.
- **The snapshot** is our own JavaScript walk of the page, open shadow roots included. It gives one line
  per heading, piece of text, and element that can be acted on: `button "Send" [ref=e2]`,
  `textbox "Name" [ref=e1] value="Ada"`, `link "Docs" [ref=e7] → /docs`. Each element that can be
  acted on gets a fresh `data-agentspace-ref` attribute, and the driver acts through that locator.
  Refs restart at `e1` on every snapshot. Password values show as `••••`. Iframes are named, not
  entered. The snapshot is cut at 20,000 characters with "scroll down and take a new snapshot".
- **Every action that may change the page returns a new snapshot**, so the model rarely asks for one.
- New tabs: the driver follows the newest tab and says so. Dialogs are dismissed and reported.
  Downloads are off.

### 5. Limits
- Page load: 30 s (`domcontentloaded`), then up to 2 s for the network to go quiet. One action: 10 s.
- The server waits 90 s for any answer, then kills the driver ("didn't answer within 90 s … the next
  action starts a fresh one"). Start-up: 60 s. Install: 10 minutes.
- **Screenshots** are the 1280×800 viewport as JPEG (quality 75), run through `process_image`
  (ADR-015: at most 2000 px a side and 4.5 MB of base64), and returned as image content after a text
  caption ("Screenshot of <title> (<url>), 1280×800."). A model that can't see images gets the caption
  plus ADR-015's note, since `strip_images` swaps only the image.
- **Steps:** no cap of the browser's own. The run's `max_turns` bounds the actions, and every action
  costs a turn.

### 6. Network
- The browser has the sandbox's network, nothing more (ADR-035's `AGENTSPACE_SANDBOX_NETWORK`). On our
  Daytona tier (1–2) that means essential services only, plus anything the session itself serves on
  `localhost`. So today its main use is **testing the app the agent builds in the sandbox**. On Tier 3+,
  or with an allow list, it reaches what that allows. No address guard: it is not our network.
- The same network fetches the install (PyPI, and Playwright's CDN for Chromium). If the tier blocks
  the CDN, the install fails, and the error says the network may be the reason. A snapshot with the
  browser baked in (§2) is then the fix.
- A page the sandbox can't reach fails `open` with Chromium's code plus a plain reason ("its network may
  only allow some sites; a page served inside the sandbox always works"), so neither the model nor the
  user is left guessing. Seen for real: `example.com` gives `ERR_CONNECTION_RESET` on Tier 1–2.
- A server the agent starts for the browser to test has to outlive the `bash` call: the tool kills its
  command's process group when it ends (ADR-036), so `cmd &` dies with it; `setsid nohup cmd &` stays.

### 7. Approval (ADR-039)
- **`browser` asks before each call** ("always allow" for the session, as `bash` does). Typing into a
  form or clicking a link can send data to any site the sandbox reaches, so no action is safe to wave
  through.
- **Without a sandbox it never asks:** every call fails at once, and asking would only make the user
  approve a failure. That is why `Tool.needs_approval` is now an ordinary attribute, which an instance
  may set, instead of a `ClassVar`.

### 8. Switching it on, and no sandbox
- `AGENTSPACE_ENABLE_BROWSER` (default `false`). `browser` is in the `all` preset only. A session stores
  its expanded tool names, so existing sessions don't gain it.
- With `AGENTSPACE_WORKSPACE_BACKEND=local` the tool stays listed (as `web_search` without a key does).
  Each call returns: "The browser needs a sandbox: it runs only in a session's own sandbox, never on
  this server … Don't call `browser` again in this session; tell the user …".

### 9. What the user sees
- The tool card names the action and its target (`browser OPEN https://…`, `browser CLICK e5`). A
  screenshot shows inline below it, without opening the card, with the page's URL as a caption. A click
  opens it full size. While the browser starts or installs, the card's live output says so.

## Alternatives considered
- **Vercel's `agent-browser` CLI (both references).** Ready-made refs and snapshots, but a dependency
  we'd have to install in every sandbox, and a CLI per action (a Daytona `exec` is 2–3 s). Our driver
  is one long-lived process and about 300 lines.
- **Chromium started once, driven over CDP from our server.** We'd need a port into the sandbox (a
  Daytona preview URL) and a CDP client on our side. The stdio pipe already exists.
- **One `exec` per action** (a script that connects to a running Chromium). Simple, but 2–3 s per
  action on Daytona, and it needs a browser kept alive in the background anyway.
- **Coordinates and screenshots (computer use).** It works on any page, but needs a model that can see
  images for every step, and it is slow and costly. Refs work for text-only models too.
- **Bake Chromium into a sandbox snapshot now (CompanyOS).** The best first-use time, but a snapshot to
  build and maintain before we know the install time is a problem. It stays the planned upgrade (§2).
- **Ask only for `open`.** It asks less, but a click or a submit sends data out just as well (§7).

## Consequences
- New: `browser/driver.py` (in the sandbox), `browser/session.py` (`SessionBrowser`, `Browsers`), and
  `tools/browser.py`. `Services` gains `browsers`. `build_tools` takes the session's `BrowserTool`.
  `run_recipe` builds it.
- `playwright==1.66.0` is a **dev** dependency, only so the real-browser tests can run the driver on the
  build machine. The server never imports Playwright.
- Tests (`tests/test_browser.py`): a scripted driver behind a fake sandbox covers the protocol, a
  single start, install on first use and a failed install, element not found, page timeout, a silent
  driver killed, a crash mid-action, a sandbox that slept, screenshots (shrunk, and seen by a blind
  model), refused arguments, no sandbox, the presets and the idle reaper. Two tests start the **real
  driver with real Chromium** through `SandboxWorkspace` over `HostBox` when Chromium is installed
  (`uv run playwright install --only-shell chromium`): read, type, click, follow a link, screenshot,
  back, and an address that refuses connections. One test runs the whole path in a **real Daytona
  sandbox** when `DAYTONA_API_KEY` is set (install timed, page served inside the sandbox). It has not
  run yet.
- Open: the real install time and whether Tier 1–2 lets the Chromium download through. Also open:
  iframes aren't listed inside, and file uploads and sign-in state that outlives the browser aren't
  built.
