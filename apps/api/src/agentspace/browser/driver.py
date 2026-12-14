"""The browser driver: runs inside a session's sandbox, never on our server (ADR-051).

The server never imports this module. It starts `python3 -u -c BOOTSTRAP` in the sandbox and sends this
file's source as the first stdin line, so the sandbox always runs the driver of the server talking to it
and no stale copy lies on its disk. After that, both sides speak JSON lines:
- the driver says hello once: `{"hello": 1, "ready": true}`, or `ready: false` with `missing`
  ("playwright" or "browser") and `error`, then exits;
- the server sends `{"id": n, "action": "...", ...}`; the driver answers `{"id": n, "ok": true, "text": ...}`
  (plus `url`, `title`, and `screenshot` as base64 JPEG) or `{"id": n, "ok": false, "kind": ..., "error": ...}`.
It exits when stdin closes, on `close`, or after `IDLE_EXIT_SECONDS` without a request (a server that lost it).
Only the standard library and Playwright: it runs on the sandbox's own Python.
"""

import base64
import json
import queue
import sys
import threading
from typing import Any

IDLE_EXIT_SECONDS = 1800
NAV_TIMEOUT_MS = 30_000
ACTION_TIMEOUT_MS = 10_000
# After an action, how long to wait for the page to settle (a fetch, an SPA render); a busy page isn't an error.
SETTLE_MS = 2_000
POPUP_WAIT_MS = 300
VIEWPORT = {"width": 1280, "height": 800}
SCREENSHOT_QUALITY = 75
MAX_SNAPSHOT_CHARS = 20_000
REF_ATTR = "data-agentspace-ref"

# Walks the page (open shadow roots included) and lists what a reader sees and what can be acted on.
# Every element that can be acted on gets a fresh `ref` attribute (e1, e2, ...); older refs are removed first.
SNAPSHOT_JS = r"""
(attr) => {
  for (const el of document.querySelectorAll(`[${attr}]`)) el.removeAttribute(attr);
  const ROLES = new Set(["button","link","checkbox","radio","tab","menuitem","option","switch","textbox",
    "combobox","searchbox","slider","spinbutton","menuitemcheckbox","menuitemradio","treeitem"]);
  const clip = (s, n) => { s = (s || "").replace(/\s+/g, " ").trim(); return s.length > n ? s.slice(0, n) + "…" : s; };
  const q = (s) => JSON.stringify(s);
  const visible = (el) => {
    if (el.getAttribute("aria-hidden") === "true") return false;
    if (el.checkVisibility) return el.checkVisibility({ visibilityProperty: true });
    return el.getClientRects().length > 0;
  };
  const roleOf = (el) => {
    const explicit = (el.getAttribute("role") || "").split(" ")[0];
    if (ROLES.has(explicit)) return explicit;
    const tag = el.tagName.toLowerCase();
    if (tag === "a" && el.hasAttribute("href")) return "link";
    if (tag === "button" || tag === "summary") return "button";
    if (tag === "select") return "combobox";
    if (tag === "textarea") return "textbox";
    if (tag === "input") {
      const t = (el.getAttribute("type") || "text").toLowerCase();
      if (t === "hidden") return null;
      if (t === "checkbox" || t === "radio") return t;
      if (["submit","button","reset","image"].includes(t)) return "button";
      if (t === "search") return "searchbox";
      if (t === "range") return "slider";
      return "textbox";
    }
    if (el.isContentEditable && !el.parentElement?.isContentEditable) return "textbox";
    return null;
  };
  const nameOf = (el) => {
    const label = el.getAttribute("aria-label");
    if (label) return label;
    const by = el.getAttribute("aria-labelledby");
    if (by) {
      const text = by.split(/\s+/).map((id) => document.getElementById(id)?.innerText || "").join(" ");
      if (text.trim()) return text;
    }
    if (el.labels && el.labels.length) return Array.from(el.labels).map((l) => l.innerText).join(" ");
    const tag = el.tagName.toLowerCase();
    if (tag === "input" || tag === "textarea") {
      const t = (el.getAttribute("type") || "").toLowerCase();
      if (["submit","button","reset"].includes(t)) return el.value;
      return el.getAttribute("placeholder") || el.getAttribute("title") || el.getAttribute("name") || "";
    }
    const text = el.innerText;
    if (text && text.trim()) return text;
    const img = el.querySelector("img[alt]");
    return el.getAttribute("title") || (img && img.getAttribute("alt")) || "";
  };
  const stateOf = (el, role) => {
    const bits = [];
    if (role === "checkbox" || role === "radio" || role === "switch") {
      const on = el.checked ?? el.getAttribute("aria-checked") === "true";
      bits.push(on ? "checked" : "unchecked");
    }
    if (role === "textbox" || role === "searchbox" || role === "combobox" || role === "slider") {
      if (el.tagName === "SELECT") bits.push(`selected=${q(clip(el.selectedOptions[0]?.text, 60))}`);
      else if (el.type === "password") bits.push(el.value ? "value=\"••••\"" : "empty");
      else if ("value" in el) bits.push(el.value ? `value=${q(clip(el.value, 60))}` : "empty");
    }
    if (el.disabled || el.getAttribute("aria-disabled") === "true") bits.push("disabled");
    if (role === "link") {
      const href = el.getAttribute("href") || "";
      if (href && !href.startsWith("javascript:")) bits.push(`→ ${clip(href, 80)}`);
    }
    return bits.length ? " " + bits.join(" ") : "";
  };
  const lines = [];
  let n = 0;
  const walk = (node) => {
    for (const child of node.childNodes) {
      if (child.nodeType === Node.TEXT_NODE) {
        const text = clip(child.textContent, 300);
        if (text && child.parentElement && visible(child.parentElement)) lines.push(`text ${q(text)}`);
        continue;
      }
      if (child.nodeType !== Node.ELEMENT_NODE) continue;
      const el = child;
      const tag = el.tagName.toLowerCase();
      if (["script","style","noscript","template","svg","head"].includes(tag)) continue;
      if (!visible(el)) continue;
      const role = roleOf(el);
      if (role) {
        n += 1;
        el.setAttribute(attr, `e${n}`);
        lines.push(`${role} ${q(clip(nameOf(el), 100))} [ref=e${n}]${stateOf(el, role)}`);
        continue; // its text is its name
      }
      const level = /^h([1-6])$/.exec(tag);
      if (level) { lines.push(`heading ${q(clip(el.innerText, 200))} [level ${level[1]}]`); continue; }
      if (tag === "img" && el.getAttribute("alt")) lines.push(`img ${q(clip(el.getAttribute("alt"), 100))}`);
      if (tag === "iframe") { lines.push("iframe (its contents aren't listed)"); continue; }
      if (el.shadowRoot) walk(el.shadowRoot);
      walk(el);
    }
  };
  if (document.body) walk(document.body);
  return lines;
}
"""


class ActionError(Exception):
    """A failed action, with the kind the server maps to a message: bad_request, not_found, timeout, crashed."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


def send(message: dict[str, Any]) -> None:
    """One JSON line on stdout."""
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def read_lines() -> "queue.Queue[str | None]":
    """stdin lines on a queue, fed by a thread, so the main loop can wait with a timeout; None when stdin closes."""
    lines: queue.Queue[str | None] = queue.Queue()

    def pump() -> None:
        for line in sys.stdin:
            lines.put(line)
        lines.put(None)

    threading.Thread(target=pump, daemon=True).start()
    return lines


class Driver:
    """One Chromium with one context; acts on its newest open page."""

    def __init__(self, playwright: Any, errors: Any) -> None:
        self.playwright = playwright
        self.errors = errors  # playwright.sync_api: Error and TimeoutError
        self.browser: Any = None
        self.context: Any = None
        self.page: Any = None
        self.notes: list[str] = []
        self.opening = False
        """True while the driver opens a tab itself."""
        """Things that happened between actions (a dialog dismissed, a tab opened), told with the next reply."""

    def launch(self) -> None:
        """Start Chromium headless on a blank page."""
        # --no-sandbox: the session's sandbox is the boundary, and Chromium's own sandbox needs privileges it lacks.
        self.browser = self.playwright.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        self.context = self.browser.new_context(viewport=VIEWPORT, accept_downloads=False)
        self.context.set_default_timeout(ACTION_TIMEOUT_MS)
        self.context.set_default_navigation_timeout(NAV_TIMEOUT_MS)
        self.context.on("page", self._on_page)
        self.page = self._new_page()

    def _new_page(self) -> Any:
        """A blank tab the driver opens itself, which `_on_page` doesn't report as news."""
        self.opening = True
        try:
            page = self.context.new_page()
        finally:
            self.opening = False
        return page

    def _on_page(self, page: Any) -> None:
        """A tab opened: watch it; if the page opened it (a link, a popup), act on it from now on, as a person would."""
        self._watch(page)
        if self.opening:
            return
        self.page = page
        self.notes.append("A new tab opened; you are on it now.")

    def _watch(self, page: Any) -> None:
        """Dismiss the page's dialogs (alert, confirm), which would otherwise block every action, and say so."""

        def on_dialog(dialog: Any) -> None:
            self.notes.append(f"The page showed a {dialog.type} dialog, dismissed: {dialog.message[:300]!r}")
            dialog.dismiss()

        page.on("dialog", on_dialog)

    def current_page(self) -> Any:
        """The page to act on; relaunches the browser if it crashed."""
        if self.browser is None or not self.browser.is_connected():
            self.launch()
            self.notes.append("The browser had crashed and was started again on a blank page.")
        if self.page.is_closed():
            pages = [p for p in self.context.pages if not p.is_closed()]
            self.page = pages[-1] if pages else self._new_page()
        return self.page

    def handle(self, request: dict[str, Any]) -> dict[str, Any]:
        """Run one action and return the reply's fields (without `id`)."""
        action = request.get("action")
        page = self.current_page()
        try:
            text = self._act(page, action, request)
        except self.errors.TimeoutError as exc:
            raise ActionError("timeout", first_line(exc)) from exc
        except self.errors.Error as exc:
            if not self.browser.is_connected() or page.is_closed():
                raise ActionError("crashed", f"The browser crashed: {first_line(exc)}") from exc
            raise ActionError("failed", first_line(exc)) from exc
        page = self.page  # a click may have opened a new tab
        reply: dict[str, Any] = {"ok": True, "url": page.url, "title": safe_title(page)}
        if action == "screenshot":
            shot = page.screenshot(type="jpeg", quality=SCREENSHOT_QUALITY)
            reply["screenshot"] = base64.b64encode(shot).decode()
            text = ""
        notes, self.notes = self.notes, []
        reply["text"] = "\n".join([*notes, text]).strip()
        return reply

    def _act(self, page: Any, action: Any, request: dict[str, Any]) -> str:
        """Do `action`; return the text for the model (a snapshot after anything that may change the page)."""
        if action == "open":
            url = str(request.get("url") or "")
            if not url.startswith(("http://", "https://")):
                raise ActionError("bad_request", "Only http:// and https:// pages can be opened.")
            try:
                response = page.goto(url, wait_until="domcontentloaded")
            except self.errors.Error as exc:
                if "net::ERR_" not in str(exc) or isinstance(exc, self.errors.TimeoutError):
                    raise
                # Tier 1-2 Daytona sandboxes block most public sites (ADR-051 §6): say so, not just the code.
                raise ActionError(
                    "unreachable",
                    f"{first_line(exc)}\nThis session's sandbox couldn't reach the page: its network may only allow "
                    "some sites. A page served inside the sandbox (http://localhost:<port>) always works.",
                ) from exc
            self._settle(page)
            status = f"The page answered HTTP {response.status}.\n" if response and response.status >= 400 else ""
            return status + self.snapshot(page)
        if action == "snapshot":
            return self.snapshot(page)
        if action == "screenshot":
            return ""
        if action in ("click", "type", "select"):
            target = self._element(page, str(request.get("ref") or ""))
            if action == "click":
                target.click()
                # A link with target=_blank or a window.open() makes its tab a moment later; let it arrive.
                page.wait_for_timeout(POPUP_WAIT_MS)
            elif action == "type":
                target.fill(str(request.get("text") or ""))
                if request.get("submit"):
                    target.press("Enter")
            else:
                option = str(request.get("text") or "")
                try:
                    target.select_option(label=option, timeout=ACTION_TIMEOUT_MS)
                except self.errors.Error:
                    target.select_option(value=option, timeout=ACTION_TIMEOUT_MS)
        elif action == "press":
            page.keyboard.press(str(request.get("key") or ""))
        elif action == "scroll":
            step = VIEWPORT["height"] * 0.8
            page.mouse.wheel(0, -step if request.get("direction") == "up" else step)
        elif action == "back":
            if page.go_back(wait_until="domcontentloaded") is None:
                raise ActionError("bad_request", "There is no earlier page in this tab.")
        else:
            raise ActionError("bad_request", f"Unknown action: {action!r}")
        self._settle(self.page)
        return self.snapshot(self.page)

    def _element(self, page: Any, ref: str) -> Any:
        """The element with this ref from the latest snapshot, or a `not_found` error saying what to do."""
        locator = page.locator(f'[{REF_ATTR}="{ref}"]') if ref.isalnum() else None
        if locator is None or locator.count() == 0:
            raise ActionError(
                "not_found",
                f"No element {ref} on the page. Refs change whenever the page changes: take a new snapshot.",
            )
        return locator.first

    def _settle(self, page: Any) -> None:
        """Wait briefly for the network to go quiet; a page that keeps polling just moves on."""
        try:
            page.wait_for_load_state("networkidle", timeout=SETTLE_MS)
        except self.errors.TimeoutError:
            pass

    def snapshot(self, page: Any) -> str:
        """The page as one line per element: headings, text, and what can be acted on, with refs."""
        try:
            lines = page.evaluate(SNAPSHOT_JS, REF_ATTR)
        except self.errors.Error as exc:
            # The page navigated while we read it (a redirect, or the error page after a failed load): once more.
            if "context was destroyed" not in str(exc):
                raise
            page.wait_for_load_state("domcontentloaded")
            lines = page.evaluate(SNAPSHOT_JS, REF_ATTR)
        head = f"Page: {safe_title(page)}\nURL: {page.url}\n"
        body, used, cut = [], 0, 0
        for line in lines:
            if used + len(line) + 1 > MAX_SNAPSHOT_CHARS:
                cut = len(lines) - len(body)
                break
            body.append(line)
            used += len(line) + 1
        tail = f"\n… {cut} more lines not shown: scroll down and take a new snapshot." if cut else ""
        return head + ("\n".join(body) or "(the page shows nothing)") + tail


def first_line(exc: BaseException) -> str:
    """Playwright's message without its call log, which can run to pages."""
    return str(exc).split("\n")[0][:500]


def safe_title(page: Any) -> str:
    """The page title, or "" while the page is navigating away."""
    try:
        return page.title()
    except Exception:
        return ""


def main() -> None:
    """Say hello, then answer requests until stdin closes, `close` comes, or nothing arrives for a long time."""
    try:
        from playwright import sync_api
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        send({"hello": 1, "ready": False, "missing": "playwright", "error": str(exc)})
        return
    playwright = sync_playwright().start()
    driver = Driver(playwright, sync_api)
    try:
        driver.launch()
    except sync_api.Error as exc:
        send({"hello": 1, "ready": False, "missing": "browser", "error": str(exc)[:2000]})
        playwright.stop()
        return
    send({"hello": 1, "ready": True})
    lines = read_lines()
    try:
        while True:
            try:
                line = lines.get(timeout=IDLE_EXIT_SECONDS)
            except queue.Empty:
                return
            if line is None:
                return
            try:
                request = json.loads(line)
            except ValueError:
                continue  # not ours (a terminal's stray bytes); the server only sends JSON
            if request.get("action") == "close":
                send({"id": request.get("id"), "ok": True, "text": "The browser was closed."})
                return
            try:
                reply = driver.handle(request)
            except ActionError as exc:
                reply = {"ok": False, "kind": exc.kind, "error": str(exc)}
            except Exception as exc:  # anything else must still answer, or the server waits for its timeout
                reply = {"ok": False, "kind": "failed", "error": f"{type(exc).__name__}: {first_line(exc)}"}
            send({"id": request.get("id"), **reply})
    finally:
        try:
            driver.browser.close()
        finally:
            playwright.stop()


if __name__ == "__main__":
    main()
