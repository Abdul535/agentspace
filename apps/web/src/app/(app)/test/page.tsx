import type { Metadata } from "next";
import { Suspense } from "react";

import { NumberStream } from "@/components/quicktest/number-stream";
import { Todos } from "@/components/quicktest/todos";
import { Skeleton } from "@/components/ui/skeleton";

export const metadata: Metadata = { title: "Test · agentspace" };

// A scratch page for trying the stack end to end: todo CRUD and a streamed count.
export default function TestPage() {
  return (
    <div className="h-full overflow-y-auto">
      <div className="mx-auto flex w-full max-w-2xl flex-col gap-8 p-6">
        <header className="flex flex-col gap-1">
          <h1 className="text-xl font-semibold tracking-tight text-balance">Test</h1>
          <p className="text-sm text-pretty text-muted-foreground">
            Test routes for the API. Todos are saved in the database, and each user sees only their own.
          </p>
        </header>
        <Todos />
        {/* The stream section reads its stream id from the URL, which is only known in the browser. */}
        <Suspense fallback={<Skeleton className="h-28 w-full" />}>
          <NumberStream />
        </Suspense>
      </div>
    </div>
  );
}
