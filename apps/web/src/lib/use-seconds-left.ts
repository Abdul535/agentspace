import { useEffect, useState } from "react";

/** Whole seconds until `deadline` (a `Date.now()` time), ticking until it passes; 0 from then on. */
export function useSecondsLeft(deadline: number): number {
  const [now, setNow] = useState(() => Date.now());
  // An effect, not a query: it only ticks a clock for the display, and stops once there is nothing left to count.
  useEffect(() => {
    const timer = setInterval(() => {
      const ticked = Date.now();
      setNow(ticked);
      if (ticked >= deadline) clearInterval(timer);
    }, 250);
    return () => clearInterval(timer);
  }, [deadline]);
  return Math.max(0, Math.ceil((deadline - now) / 1000));
}
