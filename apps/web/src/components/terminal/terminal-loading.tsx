import { LoaderCircle } from "lucide-react";

import { PANEL_ENTER } from "@/lib/motion";
import { cn } from "@/lib/utils";

/** The Terminal panel's frame while its code downloads, so opening it never flashes an empty column. */
export function TerminalPanelLoading() {
  return (
    <aside
      aria-label="Terminal"
      aria-busy="true"
      className={cn(
        "hidden w-[28rem] shrink-0 flex-col border-l bg-sidebar lg:flex xl:w-[34rem] min-[1700px]:w-[44rem]",
        // The panel's entrance plays here, so the real panel replacing this frame doesn't fade in a second time.
        PANEL_ENTER,
      )}
    >
      <header className="flex h-12 shrink-0 items-center border-b px-4">
        <h2 className="text-sm font-medium">Terminal</h2>
      </header>
      <div className="flex flex-1 flex-col items-center justify-center gap-2 text-muted-foreground" role="status">
        <LoaderCircle className="size-6 animate-spin" strokeWidth={1.75} aria-hidden />
        <p className="text-sm">Loading the terminal…</p>
      </div>
    </aside>
  );
}
