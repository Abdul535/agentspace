import { Suspense } from "react";

import { Chat } from "@/components/chat/chat";
import { ChatPageFallback } from "@/components/chat/opening-chat";

export default function SessionPage({ params }: PageProps<"/sessions/[id]">) {
  return (
    // The chat's frame while its id comes from the server, never a blank page (ADR-103).
    <Suspense fallback={<ChatPageFallback />}>
      <SessionChat params={params} />
    </Suspense>
  );
}

async function SessionChat({ params }: Pick<PageProps<"/sessions/[id]">, "params">) {
  const { id } = await params;
  // Keyed so switching sessions starts with fresh run state.
  return <Chat key={id} sessionId={id} />;
}
