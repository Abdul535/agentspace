import { NewSessionButton } from "@/components/new-session-button";
import { SetupChecklist } from "@/components/setup-checklist";

// The home page with no chat open: what a chat is, the button that starts one, and any keys still to add.
export default function Home() {
  return (
    <div className="flex h-full flex-col items-center justify-center gap-4 p-6 text-center">
      <h1 className="text-2xl font-semibold tracking-tight text-balance">Start a chat</h1>
      <p className="max-w-sm text-pretty text-muted-foreground">
        Each chat runs an agent on its own computer: it can run commands and read and write files there.
      </p>
      <NewSessionButton />
      <SetupChecklist />
    </div>
  );
}
