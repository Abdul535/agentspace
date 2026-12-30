// Stops Node's false "possible memory leak" warning on proxied /api requests. Node runtime only.
import { subscribe } from "node:diagnostics_channel";
import type { ServerResponse } from "node:http";

// A proxied request normally gets 11 `close` listeners (7 from Next's proxy, 2 from Next, 2 from Sentry), one over
// Node's default of 10. They go away with the response, so nothing leaks; 20 leaves room and still catches a real leak.
const MAX_LISTENERS = 20;

// Raises the limit on each HTTP response only, so a leak on anything else still warns at Node's default.
export function raiseResponseListenerLimit() {
  // Node publishes this for every request, before any other code sees the response.
  subscribe("http.server.request.start", (message) => {
    (message as { response: ServerResponse }).response.setMaxListeners(MAX_LISTENERS);
  });
}
