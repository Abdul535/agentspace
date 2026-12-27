// Sentry error reporting for the web app (ADR-096): off unless NEXT_PUBLIC_SENTRY_DSN was set when it was built.
import type { ExhaustiveDataCollection } from "@sentry/nextjs";

const environment = process.env.NEXT_PUBLIC_SENTRY_ENVIRONMENT || "development";

// What the browser and the Next server both start Sentry with; `dsn` undefined means don't start it.
export const sentryOptions = {
  dsn: process.env.NEXT_PUBLIC_SENTRY_DSN || undefined,
  // `staging` or `production` where deployed, so their issues stay apart from a laptop's.
  environment,
  // Every trace while checking a change locally; a sample where traffic is real, to keep within the quota.
  tracesSampleRate: environment === "development" ? 1 : 0.1,
  // Chats, sign-in codes and session cookies pass through the page: none of it is sent. The exhaustive type fails
  // the build when an SDK update adds a category, so each new one is decided here before it is collected.
  dataCollection: {
    userInfo: false,
    cookies: false,
    // Keeps the user agent (which browser broke); cookies are off above, and keys like `authorization` are always
    // filtered by the SDK.
    httpHeaders: { deny: ["cookie", "set-cookie"] },
    httpBodies: [],
    // `/auth/callback?code=…` carries a sign-in code.
    urlQueryParams: false,
    graphQL: { document: false, variables: false },
    genAI: { inputs: false, outputs: false },
    mcp: { inputs: false, outputs: false },
    databaseQueryData: false,
    queues: false,
    stackFrameVariables: false,
    frameContextLines: 5,
  } satisfies ExhaustiveDataCollection,
};
