# Redis "Timeout reading" errors after the Mac slept

## Date
2026-12-25

## Symptom
The API or worker logs `Timeout reading from 127.0.0.1:55379` (Redis), a run stalls, or a 30 s command
takes 15+ minutes. It shows up after a long unattended run (overnight, multi-agent chains), usually with a gap of
minutes to hours between tool calls in the transcript.

## Cause
The Mac went to sleep. With the lid closed on battery, macOS sleeps even when `caffeinate -i` runs, and only
gives processes short "dark wake" slices. Docker's VM pauses with it, so every connection to Postgres and Redis sees a
long silence and times out on wake. Nothing in the app is broken. (TS comparison: like a Node process whose laptop
slept; every pending `setTimeout` and socket read fires late at once.) Seen twice: about 30 and 55 minutes spent
debugging "Redis bugs", and one 7.6-hour stall of a 16-agent chain (2026-12-22, `pmset -g log` showed Clamshell
Sleep 02:23–07:22 and 14:58–17:34 IST).

## Fix
1. Check first: `pmset -g log | grep -E "Sleep|Wake" | tail -20`. A sleep that overlaps the errors is the cause.
2. Before a long run, plug the charger in and run `caffeinate -dimsu` for its whole length (`caffeinate -dimsu -w <pid>`
   ends with the process). With the lid closed, only a Mac on power with a display attached stays awake; otherwise
   keep the lid open.
3. After waking, restart what timed out (`pnpm dev:api`, a stuck test run) rather than chasing the error.

## Not a bug
A single Redis read timeout on an idle stream right after a wake. `stream_hub.py` reads with a timeout
of the block time plus 10 s (`READ_TIMEOUT_SECONDS`), so an awake machine never sees one on an idle stream.
