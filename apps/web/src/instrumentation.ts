// Runs once when the Next server starts: starts Sentry for server rendering and the sign-in proxy
// (src/proxy.ts), and raises the listener limit on responses.
import * as Sentry from "@sentry/nextjs";

import { sentryOptions } from "@/lib/sentry";

export async function register() {
  // Only the Node runtime: the app has no Edge routes, and proxy.ts runs on Node in Next 16.
  if (process.env.NEXT_RUNTIME === "nodejs") {
    // Imported here, not at the top: Next also builds this file for Edge, which lacks the Node module it uses.
    const { raiseResponseListenerLimit } = await import("@/lib/response-listener-limit");
    raiseResponseListenerLimit();
    if (sentryOptions.dsn) Sentry.init(sentryOptions);
  }
}

// Errors thrown while the server renders a page or answers a route; a no-op when Sentry wasn't started.
export const onRequestError = Sentry.captureRequestError;
