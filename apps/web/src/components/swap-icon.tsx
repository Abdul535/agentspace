import type { ReactNode } from "react";

import { cn } from "@/lib/utils";

// One of a stack of icons in the same spot (DESIGN.md "One button changes job"): the shown one sits in place, the
// others shrink, blur and fade out, so the swap reads as one icon turning into the next. Reduced motion keeps only
// the fade. The stack's parent is `relative` and sized like one icon.
export function SwapIcon({ shown, children }: { shown: boolean; children: ReactNode }) {
  return (
    <span
      aria-hidden
      className={cn(
        "absolute inset-0 flex items-center justify-center transition-[opacity,scale,filter] duration-150 ease-out motion-reduce:transition-opacity",
        !shown && "scale-25 opacity-0 blur-[4px] motion-reduce:scale-100 motion-reduce:blur-none",
      )}
    >
      {children}
    </span>
  );
}
