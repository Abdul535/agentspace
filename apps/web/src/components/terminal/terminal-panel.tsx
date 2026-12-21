"use client";

import "@xterm/xterm/css/xterm.css";

import { FitAddon } from "@xterm/addon-fit";
import { WebLinksAddon } from "@xterm/addon-web-links";
import { Terminal } from "@xterm/xterm";
import { KeyRound, LoaderCircle, Moon, Power, RotateCw, SquareTerminal, TriangleAlert, Unplug, WifiOff } from "lucide-react";
import Link from "next/link";
import { type RefObject, useEffect, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { type TerminalPhase, TerminalConnection } from "@/lib/terminal/connection";
import { cn } from "@/lib/utils";
import { ResizableAside } from "@/components/resizable-aside";

type ConnRef = RefObject<TerminalConnection | null>;

// The terminal's colours, read from the design tokens (DESIGN.md) so it follows the light and dark themes.
function themeFromTokens() {
  const css = getComputedStyle(document.documentElement);
  const token = (name: string) => css.getPropertyValue(name).trim();
  const dark = document.documentElement.classList.contains("dark");
  return {
    background: token("--sidebar"),
    foreground: token("--foreground"),
    cursor: token("--primary"),
    cursorAccent: token("--primary-foreground"),
    // Yellow at low strength: the selection reads on both themes without hiding the text under it.
    selectionBackground: dark ? "rgba(245, 197, 24, 0.28)" : "rgba(245, 197, 24, 0.4)",
  };
}

// macOS copies and pastes with ⌘; elsewhere Ctrl+C must stay "interrupt", so it is Ctrl+Shift+C / Ctrl+Shift+V.
function isMac() {
  return typeof navigator !== "undefined" && /Mac|iPhone|iPad/.test(navigator.platform);
}

/** The Terminal panel (ADR-062): a shell in the chat's workspace, with every connection state designed. */
export function TerminalPanel({ sessionId, hidden }: { sessionId: string; hidden: boolean }) {
  const host = useRef<HTMLDivElement>(null);
  const connection = useRef<TerminalConnection | null>(null);
  const terminal = useRef<Terminal | null>(null);
  const fit = useRef<FitAddon | null>(null);
  const [phase, setPhase] = useState<TerminalPhase>({ kind: "preparing" });
  // Whether a shell has ever been on screen; until then the states fill the panel instead of sitting over output.
  const [shown, setShown] = useState(false);
  // The live phase in which "End shell" was pressed, and the one in which the end was sent. Any new phase (the shell
  // ended, the connection dropped) is a new object, so both lapse on their own and never outlive that shell.
  const [confirmIn, setConfirmIn] = useState<TerminalPhase | null>(null);
  const [endingIn, setEndingIn] = useState<TerminalPhase | null>(null);
  // The first show replaces the loading placeholder, which already slid in; once hidden, each show slides in again.
  const [wasHidden, setWasHidden] = useState(hidden);
  if (hidden && !wasHidden) setWasHidden(true);

  // One terminal and one connection for the panel's life; the panel stays mounted while hidden, so the shell lives.
  useEffect(() => {
    const element = host.current;
    if (!element) return;
    const mono = getComputedStyle(document.body).getPropertyValue("--font-geist-mono").trim();
    const term = new Terminal({
      fontFamily: `${mono || "ui-monospace"}, ui-monospace, SFMono-Regular, Menlo, monospace`,
      fontSize: 12,
      lineHeight: 1.25,
      cursorBlink: true,
      scrollback: 5000,
      theme: themeFromTokens(),
      allowProposedApi: false,
    });
    const fitter = new FitAddon();
    term.loadAddon(fitter);
    // Links open in a new tab with no way back to this page.
    term.loadAddon(
      new WebLinksAddon((_event, uri) => {
        window.open(uri, "_blank", "noopener,noreferrer");
      }),
    );
    term.open(element);
    fitter.fit();
    terminal.current = term;
    fit.current = fitter;

    const conn = new TerminalConnection(
      sessionId,
      {
        write: (data) => term.write(data),
        note: (text) => term.write(`\r\n\x1b[2m[${text}]\x1b[0m\r\n`),
        reset: () => term.reset(),
        size: () => ({ cols: term.cols, rows: term.rows }),
      },
      (next) => {
        setPhase(next);
        if (next.kind === "open") setShown(true);
      },
    );
    connection.current = conn;

    const typed = term.onData((data) => conn.send(data));
    const resized = term.onResize(({ cols, rows }) => conn.resize(cols, rows));
    const mac = isMac();
    term.attachCustomKeyEventHandler((event) => {
      if (event.type !== "keydown") return true;
      const copy = mac ? event.metaKey && event.key === "c" : event.ctrlKey && event.shiftKey && event.key === "C";
      if (copy && term.hasSelection()) {
        void navigator.clipboard.writeText(term.getSelection());
        return false;
      }
      // Ctrl+Shift+V: let the browser's paste event reach the terminal instead of typing a ^V.
      if (!mac && event.ctrlKey && event.shiftKey && event.key === "V") return false;
      return true;
    });

    // Fit to the panel whenever it changes size (the window, or the panel's own width steps).
    const observer = new ResizeObserver(() => {
      if (element.offsetWidth > 0) fitter.fit();
    });
    observer.observe(element);
    // Follow the theme toggle, which flips the `dark` class on <html>.
    const themeWatch = new MutationObserver(() => {
      term.options.theme = themeFromTokens();
    });
    themeWatch.observe(document.documentElement, { attributes: true, attributeFilter: ["class"] });

    conn.begin();
    return () => {
      observer.disconnect();
      themeWatch.disconnect();
      typed.dispose();
      resized.dispose();
      conn.dispose();
      // xterm 5.5 queues a scroll sync on open that crashes if it runs after dispose (a quick unmount, like
      // React's dev double-mount), so dispose on a later tick, after that timer.
      setTimeout(() => term.dispose(), 0);
      connection.current = null;
      terminal.current = null;
    };
  }, [sessionId]);

  // Typing works only while connected; showing the panel again puts the cursor back in the shell.
  useEffect(() => {
    const term = terminal.current;
    if (!term) return;
    term.options.disableStdin = phase.kind !== "open";
    if (phase.kind === "open" && !hidden) {
      fit.current?.fit();
      term.focus();
    }
  }, [phase.kind, hidden]);

  const live = phase.kind === "open";
  const ending = live && endingIn === phase;
  const confirming = live && !ending && confirmIn === phase;
  // Over a shell that was on screen, these show as a bar so its output stays readable; the rest fill the panel.
  const asBanner =
    shown && (phase.kind === "reconnecting" || phase.kind === "ended" || phase.kind === "connecting" || phase.kind === "error");

  return (
    <ResizableAside
      panel="terminal"
      id="terminal-panel"
      aria-label="Terminal"
      enter={wasHidden}
      className={cn(
        "hidden w-[28rem] shrink-0 flex-col border-l bg-sidebar xl:w-[34rem] min-[1700px]:w-[44rem]",
        !hidden && "lg:flex",
      )}
    >
      <header className="flex h-12 shrink-0 items-center gap-2 border-b px-4">
        <h2 className="text-sm font-medium">Terminal</h2>
        <StatusMark phase={phase} />
        {live && !confirming && !ending && (
          <Tooltip>
            <TooltipTrigger asChild>
              <Button variant="ghost" size="sm" className="-mr-2 ml-auto" onClick={() => setConfirmIn(phase)}>
                <Power />
                End shell
              </Button>
            </TooltipTrigger>
            <TooltipContent side="bottom">Stop this shell and everything running in it</TooltipContent>
          </Tooltip>
        )}
      </header>

      <div className="relative min-h-0 flex-1">
        {/* The shell; kept on screen under the banners, so its output can still be read and copied. */}
        <div
          className={cn(
            "absolute inset-0 py-2 pl-3 transition-opacity duration-150",
            !shown && "invisible",
            shown && !live && "opacity-60",
          )}
        >
          <div ref={host} className="size-full" />
        </div>
        {asBanner ? (
          <Banner phase={phase} connection={connection} />
        ) : (
          <FullState phase={phase} connection={connection} sessionId={sessionId} />
        )}
        {(confirming || ending) && (
          <EndShellConfirm
            ending={ending}
            onCancel={() => {
              setConfirmIn(null);
              terminal.current?.focus();
            }}
            onEnd={() => {
              setEndingIn(phase);
              connection.current?.end();
            }}
          />
        )}
      </div>

      <footer className="flex h-8 shrink-0 items-center gap-3 border-t px-4 font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
        <span>{isMac() ? "⌘C copy · ⌘V paste" : "Ctrl+Shift+C copy · Ctrl+Shift+V paste"}</span>
        <Tooltip>
          <TooltipTrigger asChild>
            <span tabIndex={0} className="ml-auto truncate normal-case">
              Files made here show in Files
            </span>
          </TooltipTrigger>
          <TooltipContent side="top" className="max-w-64 text-pretty">
            The Files panel updates live only while the agent works. For files you make here, press its Refresh
            button, or they show on the next run.
          </TooltipContent>
        </Tooltip>
      </footer>
    </ResizableAside>
  );
}

// The small state mark next to the title.
function StatusMark({ phase }: { phase: TerminalPhase }) {
  const label =
    phase.kind === "open"
      ? "Live"
      : phase.kind === "reconnecting"
        ? "Reconnecting"
        : phase.kind === "connecting" || phase.kind === "preparing" || phase.kind === "starting"
          ? "Connecting"
          : null;
  if (!label) return null;
  return (
    <span
      role="status"
      className="flex items-center gap-1.5 font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase"
    >
      <span
        className={cn(
          "size-1.5 rounded-full",
          phase.kind === "open" ? "bg-success" : "animate-pulse bg-primary motion-reduce:animate-none",
        )}
        aria-hidden
      />
      {label}
    </span>
  );
}

// Before any shell was on screen: the whole panel says where things are.
function FullState({
  phase,
  connection,
  sessionId,
}: {
  phase: TerminalPhase;
  connection: ConnRef;
  /** The chat it belongs to, so the "Add key" link can bring the user back to it. */
  sessionId: string;
}) {
  switch (phase.kind) {
    case "preparing":
    case "connecting":
      return (
        <Centered icon={<LoaderCircle className="animate-spin" />} title="Connecting to this chat's computer…" role="status" />
      );
    case "starting":
      return (
        <Centered
          icon={<LoaderCircle className="animate-spin" />}
          title="Starting this chat's computer…"
          text="Usually a few seconds. Its files are kept."
          role="status"
        />
      );
    case "reconnecting":
      return <Centered icon={<LoaderCircle className="animate-spin" />} title="Reconnecting…" role="status" />;
    case "away":
      if (phase.status === "asleep") {
        return (
          <Centered icon={<Moon />} title="This chat's computer is asleep" text={phase.message} role="status">
            <Button size="sm" onClick={() => connection.current?.startComputer()}>
              <Moon />
              Wake it and open a shell
            </Button>
            <Hint>Waking takes a few seconds. It sleeps again after a while without use.</Hint>
          </Centered>
        );
      }
      if (phase.status === "empty") {
        return (
          <Centered icon={<SquareTerminal />} title="No computer yet" text={phase.message} role="status">
            <Button size="sm" onClick={() => connection.current?.startComputer()}>
              <Power />
              Start it
            </Button>
            <Hint>It runs on your Daytona account, which bills a little while it&apos;s on. It sleeps after a while without use.</Hint>
          </Centered>
        );
      }
      if (phase.status === "no_key") {
        return (
          <Centered icon={<KeyRound />} title="Add your Daytona API key" text={phase.message}>
            <Button size="sm" asChild>
              <Link href={`/keys?next=/sessions/${encodeURIComponent(sessionId)}`}>Add key</Link>
            </Button>
          </Centered>
        );
      }
      return <Centered icon={<SquareTerminal />} title="The terminal is off here" text={phase.message} />;
    case "gone":
      return (
        <Centered
          icon={<Unplug />}
          title="This chat is gone"
          text="It was deleted, or it isn't yours, so there's no computer to open a shell on."
        />
      );
    case "ended":
      return (
        <Centered icon={<Unplug />} title="No shell running" text={phase.message}>
          <ShellAgain phase={phase} connection={connection} />
        </Centered>
      );
    case "error":
      return (
        <Centered icon={<TriangleAlert className="text-destructive" />} title="The terminal couldn't open" text={phase.message} role="alert">
          <Button size="sm" variant="outline" onClick={() => connection.current?.retryNow()}>
            <RotateCw />
            Retry
          </Button>
        </Centered>
      );
    case "open":
      return null;
  }
}

// Over a shell that was on screen: a bar at the top that says what happened and what to do.
function Banner({ phase, connection }: { phase: TerminalPhase; connection: ConnRef }) {
  let body: React.ReactNode = null;
  if (phase.kind === "reconnecting") {
    body = (
      <>
        {phase.offline ? <WifiOff className="size-4 shrink-0" /> : <LoaderCircle className="size-4 shrink-0 animate-spin" />}
        <span className="min-w-0 flex-1 text-pretty">
          {phase.offline
            ? "You're offline. The shell keeps running for a minute; it reconnects when the network is back."
            : `Connection lost. Reconnecting (try ${phase.attempt})… The shell keeps running meanwhile.`}
        </span>
        <Button size="xs" variant="outline" onClick={() => connection.current?.retryNow()}>
          Reconnect now
        </Button>
      </>
    );
  } else if (phase.kind === "connecting") {
    body = (
      <>
        <LoaderCircle className="size-4 shrink-0 animate-spin" />
        <span className="min-w-0 flex-1">Connecting…</span>
      </>
    );
  } else if (phase.kind === "ended") {
    body = (
      <>
        <Unplug className="size-4 shrink-0" />
        <span className="min-w-0 flex-1 text-pretty">{phase.message}</span>
        <ShellAgain phase={phase} connection={connection} size="xs" />
      </>
    );
  } else if (phase.kind === "error") {
    body = (
      <>
        <TriangleAlert className="size-4 shrink-0 text-destructive" />
        <span className="min-w-0 flex-1 text-pretty text-destructive">{phase.message}</span>
        <Button size="xs" variant="outline" onClick={() => connection.current?.retryNow()}>
          <RotateCw />
          Retry
        </Button>
      </>
    );
  }
  return (
    <div
      role={phase.kind === "error" ? "alert" : "status"}
      className="absolute inset-x-0 top-0 flex items-center gap-2.5 border-b bg-card px-3 py-2 text-xs animate-in duration-150 fade-in motion-reduce:animate-none"
    >
      {body}
    </div>
  );
}

// "End shell", second step: a bar over the shell's top that names what stops, with the verb on the button. Esc cancels.
function EndShellConfirm({ ending, onCancel, onEnd }: { ending: boolean; onCancel: () => void; onEnd: () => void }) {
  return (
    <div
      role="group"
      aria-label="End the shell?"
      onKeyDown={(event) => {
        if (event.key === "Escape" && !ending) onCancel();
      }}
      className="absolute inset-x-0 top-0 flex items-center gap-2.5 border-b bg-card px-3 py-2 text-xs animate-in duration-150 fade-in motion-reduce:animate-none"
    >
      {ending ? (
        <span role="status" className="flex min-w-0 flex-1 items-center gap-2 text-muted-foreground">
          <LoaderCircle className="size-4 shrink-0 animate-spin" />
          Ending the shell…
        </span>
      ) : (
        <>
          <Power className="size-4 shrink-0 text-muted-foreground" />
          <span className="min-w-0 flex-1 text-pretty">
            End this shell? Everything running in it stops. Its files stay.
          </span>
          {/* Focus lands on the safe choice, since the button that opened this is gone. */}
          <Button size="xs" variant="ghost" onClick={onCancel} autoFocus>
            Cancel
          </Button>
          <Button size="xs" variant="destructive" onClick={onEnd}>
            <Power />
            End shell
          </Button>
        </>
      )}
    </div>
  );
}

// After a shell ended: start a new one, or take one back from another tab.
function ShellAgain({
  phase,
  connection,
  size = "sm",
}: {
  phase: Extract<TerminalPhase, { kind: "ended" }>;
  connection: ConnRef;
  size?: "sm" | "xs";
}) {
  if (phase.canResume) {
    return (
      <Button size={size} variant="outline" onClick={() => connection.current?.retryNow()}>
        Use it here
      </Button>
    );
  }
  return (
    <Button size={size} onClick={() => connection.current?.newShell()}>
      <SquareTerminal />
      New shell
    </Button>
  );
}

function Centered({
  icon,
  title,
  text,
  role,
  children,
}: {
  icon: React.ReactNode;
  title: string;
  text?: string;
  role?: "status" | "alert";
  children?: React.ReactNode;
}) {
  return (
    <div
      role={role}
      className="absolute inset-0 flex flex-col items-center justify-center gap-2 bg-sidebar px-8 text-center"
    >
      <span className="text-muted-foreground [&_svg]:size-6 [&_svg]:stroke-[1.75]" aria-hidden>
        {icon}
      </span>
      <p className="font-medium text-balance">{title}</p>
      {text && <p className="max-w-80 text-xs text-pretty text-muted-foreground">{text}</p>}
      {children && <div className="mt-2 flex flex-col items-center gap-2">{children}</div>}
    </div>
  );
}

function Hint({ children }: { children: React.ReactNode }) {
  return <p className="max-w-72 text-[11px] text-pretty text-muted-foreground">{children}</p>;
}
