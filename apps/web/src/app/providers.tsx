"use client";

import * as Sentry from "@sentry/nextjs";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ReactQueryDevtools } from "@tanstack/react-query-devtools";
import { useEffect, useState } from "react";

import { RateLimitNotice } from "@/components/rate-limit-notice";
import { TooltipProvider } from "@/components/ui/tooltip";
import { revokeStaleFileUrls } from "@/lib/api/files";
import { revokeDroppedImages } from "@/lib/api/images";
import { revokeDroppedOutputs } from "@/lib/api/outputs";
import { rateLimitWait } from "@/lib/api/rate-limit";
import { busyWait } from "@/lib/api/transfers";
import { onSessionEnded, supabase } from "@/lib/auth/browser";

export function Providers({ children }: { children: React.ReactNode }) {
  // One client per browser tab; created in state so it survives re-renders.
  const [queryClient] = useState(
    () =>
      new QueryClient({
        defaultOptions: {
          queries: {
            staleTime: 30_000,
            // A request refused over a rate limit is tried again once its budget is back, never sooner (ADR-085),
            // and a transfer refused as busy once the server said (ADR-086); any other failure backs off as
            // TanStack's default does.
            retryDelay: (failures, error) =>
              rateLimitWait(error) ?? busyWait(error) ?? Math.min(1000 * 2 ** failures, 30_000),
          },
        },
      }),
  );

  // Shown files' object URLs live as long as their cached bytes (ADR-056).
  useEffect(() => revokeDroppedOutputs(queryClient), [queryClient]);
  // So do the files panel's, until a refetch replaces them (ADR-058).
  useEffect(() => revokeStaleFileUrls(queryClient), [queryClient]);
  // And saved chat images', fetched by id (ADR-077).
  useEffect(() => revokeDroppedImages(queryClient), [queryClient]);

  // A session that ends outside this page (sign-out in another tab, a refresh that failed) sends us to sign in.
  useEffect(() => {
    const listener = supabase?.auth.onAuthStateChange((event, session) => {
      // What the browser reports to Sentry carries who it hit, by id only (ADR-096); a no-op when it's off.
      Sentry.setUser(session ? { id: session.user.id } : null);
      if (event === "SIGNED_OUT") onSessionEnded();
    });
    return () => listener?.data.subscription.unsubscribe();
  }, []);

  return (
    <QueryClientProvider client={queryClient}>
      {/* One provider so every tooltip shares the same open delay. */}
      <TooltipProvider delayDuration={300}>
        {children}
        <RateLimitNotice />
      </TooltipProvider>
      <ReactQueryDevtools initialIsOpen={false} />
    </QueryClientProvider>
  );
}
