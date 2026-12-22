# ADR-086 — Big files streamed, a few at a time per server, and kept in an S3 bucket

- **Status:** Accepted
- **Date:** 2026-12-22
- **Deciders:** project owner

## Context
Scaling item #12. Two problems with big files:

- **Held whole in memory.** A workspace download read the whole file (up to 25 MB, ADR-058) before sending it, an
  output (ADR-056) was read whole out of its row, and an export was built whole (ADR-043 §4). With the load test
  (`loadtest big-downloads`), 100 downloads at once of a 25 MB file took one API process from 191 MB to **2,005 MB**.
  A production API task has 1 GB (ADR-082 §6): it would be killed, and every chat stream on it dropped.
- **Kept in Postgres.** Shown files (ADR-056, up to 200 MB a chat) and pasted pictures (ADR-077 §5) keep their bytes in
  `bytea` columns: the most expensive storage we have, copied into every backup, and read through the connection
  pool that requests share (ADR-074, ADR-081).

## Decision

### 1. Stream, never hold a whole file
- **Workspace files:** `Workspace.open_read(path, max_bytes=…)` checks the path and size like `read_bytes` (a file
  over the cap is refused from its size, before any of it is read), then gives a `FileStream`: the size first, then
  pieces of 256 KiB (`PIECE_BYTES`). The local backend reads the file a piece at a time on a thread; the sandbox
  backend uses Daytona's `fs.download_file_stream`. The type is sniffed from the first piece.
- **Outputs and pictures:** `blobs.open_bytes` streams them from the bucket (§3), or from their row 4 MiB at a time
  (`substring()`), the DB connection given back between slices (ADR-074).
- **Export:** written and sent 100 messages at a time (`EXPORT_BATCH`); each batch reads its messages and the images
  it embeds, gives the connection back, and is rendered on a worker thread. The 50 MB cap stays.
- Files and outputs send `Content-Length` before the first byte, so the browser shows progress and a cut body reads as
  cut. `ClosingStreamingResponse` closes the source (file, sandbox stream, bucket stream) as soon as the browser
  leaves; Starlette's `StreamingResponse` only stops reading it.

### 2. A few big transfers at a time per server
`app.state.transfers` is a `Transfers(limit, wait)`: an `asyncio.Semaphore` of `AGENTSPACE_MAX_TRANSFERS` (16) slots.
A route-level dependency (`transfer_slot`) takes a slot before the route opens its DB session (only the sign-in and
request-budget checks run earlier, and they use none), so a waiting request holds no DB connection. It gives the slot
back once the last piece is sent or the browser has gone. Guarded routes: workspace file content (preview and
download), `GET /outputs/{id}` and the export. Pictures are not guarded: they are small (shrunk on the way in,
ADR-015), and a chat page asks for many at once.

Past the limit a request waits up to `AGENTSPACE_TRANSFER_WAIT_SECONDS` (5 s) for a slot, then gets a **503**
`{"code": "busy", "message": "The server is busy sending other files. Try again in 3 s.", "retry_after": 3}` with
`Retry-After: 3`. Sixteen streams of 256 KiB pieces hold a few MB; on loopback, 16 downloads of 25 MB end within about
a second, so a burst of 100 drains within the wait.

### 3. Bytes in an S3-compatible bucket when one is set
- **Settings:** `AGENTSPACE_STORAGE_BUCKET`, `AGENTSPACE_STORAGE_REGION` and `AGENTSPACE_STORAGE_ENDPOINT` (for MinIO,
  Supabase Storage's S3 endpoint or a test double; path-style URLs). Credentials come from the AWS chain: the ECS
  task role in production, `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` elsewhere. No new secret.
- **No bucket** (local mode, the tests by default): bytes stay in their rows, as before.
- **Keys:** `<user_id>/<session_id>/<outputs|images>/<row id>`. A chat's objects share a prefix, so deleting the chat
  deletes them with one listing.
- **Rows:** `output_files` and `images` gain `object_key`, and `data` becomes nullable. A check
  `(data IS NULL) <> (object_key IS NULL)` keeps the bytes in exactly one place. The migration adds it `NOT VALID`
  under a 5 s lock timeout, then validates it after its commit, so no table is locked while its rows are read.
- **One module decides where bytes live:** `agentspace/blobs.py`. The bucket rides on the DB session factory
  (`session_factory(engine, bucket=…)`), so `save_images`, `OutputStore.save`, the routes and the export reach it
  through the DB session they already have. Queries load rows with `data` deferred and `raiseload`, so code that
  reads the bytes off a row by mistake fails loudly instead of loading a whole file.
- **Client: obstore** (Python bindings of Rust's `object_store`). It is async, streams reads, uploads big files in
  parts, retries with backoff, and follows the AWS credential chain, ECS container credentials included. It was already
  installed as a dependency of Daytona's SDK, so the image doesn't grow. aioboto3/aiobotocore pull in botocore's
  catalog of every AWS service and pin its version tightly; boto3 on threads blocks a thread per transfer; signing
  requests by hand with httpx means writing our own retries, multipart and credential refresh.
- **Tests: moto's `ThreadedMotoServer`** (dev dependencies `moto[s3]`, `flask`, `flask-cors`). It is a real S3
  endpoint over HTTP in the test process: offline, no Docker, and obstore talks to it as it does to AWS. Moto's
  in-process mock can't be used: it patches botocore, which obstore (Rust) never calls. MinIO in Docker would be one
  more container for CI.

### 4. The browser gets the bytes through the API, not signed URLs
`GET /outputs/{id}` and `GET /images/{id}` still serve the bytes, now a piece at a time from wherever they are:

- one code path for both places, so local mode and production behave alike;
- the owner check on every request (ADR-025: someone else's file is a 404);
- our headers on every answer: the sandbox CSP, `nosniff`, `attachment` (so HTML and SVG download, never render on
  our origin) and `no-store`. S3 can't send a CSP or `nosniff` at all (only a CDN in front of it could);
- no bearer URLs in history and logs (ADR-056 rejected those), no CORS on the bucket, which stays fully private;
- the transfer guard (§2) and the request budgets (ADR-085) still apply.

The cost is the bytes passing through the API: bandwidth and some CPU, but flat memory (§1). If that ever matters,
signed URLs for images only would be the next step.

### 5. Older rows are read as they are, not moved
Rows saved before a bucket was set (or while it was failing, §6) keep `data` and no key. Every read goes through
`blobs`, which reads either shape, so nothing is copied at deploy: no long job, no downtime, and nothing to undo. A
backfill can come later if Postgres's size matters.

### 6. Sad paths
- **The upload fails** (unreachable, refused, 30 s timeout): the bytes go in the row instead, with a warning in the
  log. Saving matters more than where.
- **The row never commits after its upload** (the chat's cap refuses it, a prompt is rolled back, an error in the
  transaction): the object is deleted again in the background. SQLAlchemy session events (`after_commit`,
  `after_transaction_end`) track the objects uploaded in each transaction.
- **The object is missing** (deleted by hand, lost): the output and picture routes answer 404 ("This file no longer
  exists.", "This image no longer exists."). A model request gets a short note in the picture's place (`LOST_IMAGE`,
  as for a deleted row), and the export notes it.
- **The bucket fails a read:** 502 "The file store didn't answer. Try again in a moment." The cause goes to the log.
- **A chat is deleted:** its rows cascade as before, then its prefix is deleted. A failed deletion warns and leaves
  the objects for a sweep (not built).
- **The per-chat cap (ADR-056 §6):** checked before the upload, so a full chat costs no upload, and again under the
  advisory lock after it, so two parallel saves can't both fit. The refused one's object is deleted.
- **Deleted while being sent:** the stream ends early and the browser sees an unfinished download.
- **No DB connection is held while the bucket answers** (ADR-074): a shown file's upload and every read come after
  `release(db)` (`open_bytes` and `read_bytes` give the connection back themselves). A prompt's pictures are the
  exception, uploaded inside its transaction (not built, below).
- **Every failed call is counted:** `FileStoreFailures`, a CloudWatch metric written like ADR-079's `RunsSwept`, with
  the operation (put, get, stream, list, delete) in the log line. Its alarm goes off at the first failure in 5
  minutes: the client's retries absorb the usual blips, and a fallback to Postgres is invisible to users otherwise.

### 7. The web app
The API client turns a 503 `busy` into a `ServerBusyError`. File previews, output cards, downloads and exports retry
it up to 3 times, each after `Retry-After` plus up to a second of jitter. Meanwhile a `BusyCue` counts down ("The
server is busy sending other files: trying again in 3 s"). When the retries run out, the designed error says the same
and to try again in a few seconds. A body cut off midway is "The download was cut off before it finished. Try again."

### 8. Infrastructure (`infra/terraform/storage.tf`)
- The bucket `<name>-files-<account id>`: private (public access blocked, bucket owner enforced), encrypted (SSE-S3),
  HTTPS only, `prevent_destroy`.
- Lifecycle rules: incomplete multipart uploads aborted after a day; objects moved to Intelligent-Tiering after
  30 days.
- The API gets a task role (it had none), and it and the worker's role get read, write, delete and abort-multipart on
  the bucket's objects and list on the bucket.
- Both task definitions get `AGENTSPACE_STORAGE_BUCKET` and `AGENTSPACE_STORAGE_REGION`.
- The alarm `<name>-file-store-failures` on `FileStoreFailures` notifies the alerts topic.

### Rollout (project owner)
1. `terraform apply` in `infra/terraform`: it creates the bucket, the API's task role, the policies, and new task
   definitions with the two variables.
2. Deploy as usual. The migration adds `object_key` and the checks and rewrites no row.
3. Check it: show a file in a chat, then find its object under `<user>/<chat>/outputs/` in the bucket. The logs should
   have no "Kept … in Postgres, as the file store failed", and the file store alarm should stay OK.
4. Existing rows need nothing (§5). If Postgres's size matters later, a backfill can copy each row's `data` to its key
   and clear `data`.
5. To go back, remove the two variables: new rows go to Postgres again, while rows with a key still need the bucket.
   Code from before this change reads only `data`, so rolling the code back leaves files with a key unreadable until
   it rolls forward again. The migration's downgrade refuses while any row has a key.

Elsewhere (MinIO, Supabase Storage): set `AGENTSPACE_STORAGE_BUCKET`, `AGENTSPACE_STORAGE_ENDPOINT` (and the region if
it needs one) and `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY`.

**Not built:** a sweep for orphaned objects (left when a process dies between upload and commit, or a chat's deletion
fails): a periodic job listing the bucket against the rows would fix it. Pictures upload inside their prompt's
transaction, one at a time (`shortcut:` in `session/images.py`). A picture sent to the model is read whole, as it
must be for base64. Pictures aren't counted by the guard.

## Alternatives considered
- **Signed URLs, the browser reading the bucket directly**: less traffic through the API. But the URLs are bearer
  secrets, the bucket needs CORS, headers are fixed per object, and rows that keep their bytes can't be signed, so
  there would be two paths. Rejected for now (§4).
- **Supabase Storage's own API**: we already run Supabase, but it is one more client and auth model (a service key in
  the API). Its S3 endpoint works with this design through `AGENTSPACE_STORAGE_ENDPOINT`.
- **Stream, but keep the bytes in Postgres**: fixes memory, not the database growing by up to 200 MB a chat. Rejected.
- **Move every row's bytes at deploy**: one shape to read, but a long copy at deploy and a harder way back. Rejected
  (§5).
- **No guard, streaming only**: memory stays flat, but sockets, sandbox streams and CPU grow without a bound under a
  burst, and one user's script could take them all.

## Consequences
- 100 downloads at once of a 25 MB file: the API's memory peaked at 215 MB (from 193 MB) instead of 2,005 MB, and all
  100 got the whole file (99 before). The time to the first byte grew (p50 431 → 712 ms) as downloads wait for a slot.
- With the bucket set, Postgres stops growing with files and pictures; S3 bills by GB stored and by request.
- Superseded in part: ADR-056 §1 (bytes in `output_files.data`) and its "not built: object storage", ADR-077 §5
  (`images` holds the bytes) and ADR-043 §4 (the export built in memory).
- Code that needs a stored file's bytes goes through `agentspace.blobs`, never `row.data`.
- New settings to size per task: `AGENTSPACE_MAX_TRANSFERS` and `AGENTSPACE_TRANSFER_WAIT_SECONDS`. obstore becomes a
  direct dependency (it was already installed); moto, flask and flask-cors are dev-only.
