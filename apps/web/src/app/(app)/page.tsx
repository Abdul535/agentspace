import { Suspense } from "react";

import { NewChatFromUrl } from "@/components/chat/new-chat";

// The home page: a new chat's message box, made into a chat only when its first message is sent (ADR-097).
export default function Home() {
  return (
    // The agent to start with comes from the URL (`?agent=`), which is only known per request.
    <Suspense>
      <NewChatFromUrl />
    </Suspense>
  );
}
