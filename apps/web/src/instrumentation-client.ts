// Runs in the browser before the app is interactive: starts Sentry when it is configured (src/lib/sentry.ts).
import * as Sentry from "@sentry/nextjs";

import { sentryOptions } from "@/lib/sentry";

if (sentryOptions.dsn) Sentry.init(sentryOptions);

// Each App Router navigation becomes a trace, so a slow page shows where its time went.
export const onRouterTransitionStart = Sentry.captureRouterTransitionStart;
