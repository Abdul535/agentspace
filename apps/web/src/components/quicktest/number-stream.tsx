"use client";

import { CircleAlert, Play, Square } from "lucide-react";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { createNumberStream, followNumbers, type StreamedNumber } from "@/lib/api/quicktest";

type Status = "idle" | "streaming" | "done" | "stopped" | "error";

// The stream section: pick a start number and a count, then watch the values arrive one by one.
// The stream's id goes in the URL (`?stream=…&count=…`), so a reload or a later visit picks the same stream up.
export function NumberStream() {
  const searchParams = useSearchParams();
  const router = useRouter();
  const pathname = usePathname();
  const [number, setNumber] = useState("1");
  const [count, setCount] = useState(() => searchParams.get("count") ?? "10");
  const [values, setValues] = useState<StreamedNumber[]>([]);
  // How many numbers the stream being shown will have; the inputs may be edited meanwhile.
  const [total, setTotal] = useState(0);
  const [status, setStatus] = useState<Status>("idle");
  const [error, setError] = useState("");
  // Shown while the connection is down and the stream is being picked up again; empty otherwise.
  const [reconnect, setReconnect] = useState("");
  const abort = useRef<AbortController | null>(null);
  // The stream named in the URL when the page opened: the one to pick up again.
  const resumeFrom = useRef({ stream: searchParams.get("stream"), count: Number(searchParams.get("count")) || 0 });

  // Show a stream's numbers from the first (Redis still has them all), then live ones until it ends.
  const follow = useCallback(
    async (streamId: string, streamTotal: number, controller: AbortController) => {
      setValues([]);
      setTotal(streamTotal);
      setStatus("streaming");
      try {
        for await (const item of followNumbers(streamId, controller.signal)) {
          if (item.type === "reconnecting") {
            setReconnect(`Connection lost: reconnecting (try ${item.attempt} of ${item.maxAttempts})…`);
            continue;
          }
          setReconnect("");
          setValues((prev) => [...prev, item.number]);
        }
        setStatus("done");
      } catch (err) {
        // A follow replaced by a newer one (Stream pressed again, or React re-running the effect) says nothing.
        if (abort.current !== controller) return;
        setReconnect("");
        if (controller.signal.aborted) return setStatus("stopped");
        setError(err instanceof Error ? err.message : "Stream failed");
        setStatus("error");
      }
    },
    [],
  );

  // On opening the page with a stream in the URL, pick it up again; stop listening when the page goes away.
  useEffect(() => {
    const { stream, count: streamTotal } = resumeFrom.current;
    const controller = new AbortController();
    abort.current = controller;
    if (stream) void follow(stream, streamTotal, controller);
    return () => abort.current?.abort();
  }, [follow]);

  const countValue = Number(count);
  const invalid =
    number.trim() === "" || !Number.isInteger(Number(number))
      ? "Start must be a whole number"
      : !Number.isInteger(countValue) || countValue < 1 || countValue > 100
        ? "Count must be 1 to 100"
        : "";
  const streaming = status === "streaming";

  async function start(e: React.FormEvent) {
    e.preventDefault();
    if (invalid || streaming) return;
    const controller = new AbortController();
    abort.current?.abort();
    abort.current = controller;
    setValues([]);
    setError("");
    setReconnect("");
    setTotal(countValue);
    setStatus("streaming");
    let streamId: string;
    try {
      streamId = await createNumberStream(Number(number), countValue, controller.signal);
    } catch (err) {
      if (controller.signal.aborted) return setStatus("stopped");
      setError(err instanceof Error ? err.message : "Couldn't start the stream");
      return setStatus("error");
    }
    // Remember the stream in the URL (replacing, not adding a history entry), so a reload picks it up again.
    router.replace(`${pathname}?${new URLSearchParams({ stream: streamId, count: String(countValue) })}`, {
      scroll: false,
    });
    await follow(streamId, countValue, controller);
  }

  return (
    <section className="flex flex-col gap-3">
      <h2 className="text-sm font-semibold">Number stream</h2>
      <form onSubmit={start} className="flex flex-wrap items-end gap-2">
        <div className="flex flex-col gap-1.5">
          <Label htmlFor="qt-number">Start</Label>
          <Input
            id="qt-number"
            type="number"
            step={1}
            value={number}
            onChange={(e) => setNumber(e.target.value)}
            disabled={streaming}
            className="w-28"
          />
        </div>
        <div className="flex flex-col gap-1.5">
          <Label htmlFor="qt-count">Count</Label>
          <Input
            id="qt-count"
            type="number"
            min={1}
            max={100}
            step={1}
            value={count}
            onChange={(e) => setCount(e.target.value)}
            disabled={streaming}
            className="w-28"
          />
        </div>
        {streaming ? (
          <Button type="button" variant="outline" onClick={() => abort.current?.abort()}>
            <Square />
            Stop
          </Button>
        ) : (
          <Tooltip>
            <TooltipTrigger asChild>
              <span tabIndex={invalid ? 0 : -1}>
                <Button type="submit" disabled={!!invalid}>
                  <Play />
                  Stream
                </Button>
              </span>
            </TooltipTrigger>
            {invalid && <TooltipContent>{invalid}</TooltipContent>}
          </Tooltip>
        )}
      </form>

      <p className="text-xs text-muted-foreground tabular-nums" aria-live="polite">
        {status === "idle" && "Press Stream to count up from Start, one value every 300 ms, through a Redis Stream."}
        {status === "streaming" && (reconnect || `Streaming… ${values.length}${total ? ` of ${total}` : ""}`)}
        {status === "done" && `Done: got all ${values.length} values.`}
        {status === "stopped" &&
          `Stopped listening after ${values.length} values. The server keeps counting: reload to catch up.`}
      </p>
      {status === "error" && (
        <p className="flex items-center gap-2 text-sm text-destructive">
          <CircleAlert className="size-4 shrink-0" />
          Stream failed: {error}
        </p>
      )}
      {values.length > 0 && (
        <ol className="flex flex-wrap gap-1.5">
          {values.map((v) => (
            <li
              key={v.index}
              className="animate-in border bg-card px-2 py-1 font-mono text-sm tabular-nums duration-200 fade-in"
            >
              {v.value}
            </li>
          ))}
        </ol>
      )}
    </section>
  );
}
