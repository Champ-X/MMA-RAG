# Tessmora knowledge CLI

Run these examples from the skill directory, or use `skills/mma-rag/scripts/mma-rag` from the source checkout. The separate `tessmora` command manages Docker installation and instance lifecycle.

## Connection and output

| Setting | Meaning |
| --- | --- |
| `MMA_RAG_BASE_URL` or `--base-url` | Defaults to the source backend at `http://127.0.0.1:8000`. Use the published web port for Docker, usually `http://localhost:3001`. A private desktop API uses its own listener address. |
| `MMA_RAG_API_TOKEN` or `--token-file PATH` | Optional bearer credential for this address. An explicit plain-text token file takes precedence over the environment. Docker Pi uses the instance credential, and the private desktop listener requires its workspace credential. |
| `MMA_RAG_TIMEOUT_SECONDS` or `--timeout` | HTTP request timeout in seconds, default 360. |
| `MMA_RAG_UPLOAD_TIMEOUT_SECONDS` or `--upload-timeout` | Upload timeout in seconds, default 1800. |
| `MMA_RAG_ALLOWED_ROOTS` or `--allow-root` | Upload directories. Repeat the flag or separate environment entries with a comma or the OS path separator. |

Place global options before the command. Use the final API address without a login fragment. Requests to loopback addresses bypass environment proxies. For a credentialed remote service, use its HTTPS address.

```bash
scripts/mma-rag --base-url http://localhost:3001 --pretty health
```

Each invocation writes one JSON result to stdout, except for human-readable `--help`. Check the exit code and `ok` before accessing `data`.

```json
{"ok":true,"schema_version":"1","command":"health","data":{"status":"healthy"}}
```

## Knowledge bases and ingestion

```bash
scripts/mma-rag kb list
scripts/mma-rag kb show --kb-id KB_ID
scripts/mma-rag kb create --name NAME --description TEXT
scripts/mma-rag file list --kb-id KB_ID
scripts/mma-rag --allow-root /approved ingest files --kb-id KB_ID \
  --path /approved/document.pdf --path /approved/video.mp4
scripts/mma-rag ingest status --processing-id JOB_A --processing-id JOB_B
scripts/mma-rag ingest wait --processing-id JOB_A --processing-id JOB_B \
  --timeout 5400 --poll-interval 2
scripts/mma-rag ingest retry --processing-id JOB_A
scripts/mma-rag ingest cancel --processing-id JOB_B
```

Explicit roots and environment roots are combined. If both are absent, uploads are allowed from the current directory and the user's Desktop, Documents and Downloads. The CLI checks resolved paths and supported file types before uploading.

Submission returns one receipt per file. A 202 can contain rejections. On partial failure, inspect `error.details.results` and keep `error.details.processing_ids` for accepted files. The wait timeout after `ingest wait` is a polling budget (default 5400 seconds). On timeout, use the same IDs to check again. Batch polling supports older services with only per-job progress endpoints.

Retry uses the saved source and the same job and file IDs. Check `retry_supported`, `retryable` and `recovery_hint` on the job. If the Desktop queue reports an unknown provider outcome, `--confirm-provider-retry` authorizes repeating that call, which may incur another charge. Desktop cancellation can return `stage: cancelling` while a worker stops. Read the final state with `ingest status`.

## Evidence and answers

```bash
scripts/mma-rag search --query "什么情况下必须回滚？" --kb-id KB_ID --top-k 8
scripts/mma-rag search --query "Compare the diagrams" --language en-US \
  --selected-file KB_A FILE_A --selected-file KB_B FILE_B --modality image
scripts/mma-rag ask --query "总结回滚流程" --kb-id KB_ID --file-id FILE_ID --agent-mode auto
```

Repeat `--kb-id` for whole-library retrieval. Use `--file-id` with a single library, or repeat `--selected-file KB_ID FILE_ID` for an explicit set across libraries. Selecting files limits retrieval to those files. The same scope flags work with `search`, `ask` and `pi start`. All three accept `--language zh-CN|en-US`.

`search` returns up to `--top-k` evidence items (1–50, default 8). Repeat `--modality` to filter returned evidence by `doc`, `image`, `audio` or `video`. Use each hit's own `source` fields for file identity, one-based pages and time in seconds. Page ranges may include `page_end`. A missing page or end time stays unknown.

`ask` returns the answer and compact citations. It accepts `--agent-mode direct|auto|agent` and `--session-id` for follow-up questions. Citations can carry `page_number`, `page_end`, `start_sec`, `end_sec` and older nested metadata.

## Pi research

```bash
scripts/mma-rag pi config
scripts/mma-rag pi start --query "Compare both sources and cite the differences" \
  --selected-file KB_A FILE_A --selected-file KB_B FILE_B --language en-US \
  --session-id research-session --request-id compare-run-01
scripts/mma-rag pi list --session-id research-session
scripts/mma-rag pi status --run-id RUN_ID
scripts/mma-rag pi evidence --run-id RUN_ID
scripts/mma-rag pi input --run-id RUN_ID --mode reply --message "Use the 2025 figures" \
  --request-id clarification-01
scripts/mma-rag pi cancel --run-id RUN_ID
```

Choose a fresh request ID of at least eight characters for each new start or input. Keep the same ID, session and payload when retrying a lost response. `pi start` returns the run's `id` and `status`. An optional `--model` selects a model from `pi config`.

Read `pi status` while the run is queued, running or cancelling. A completed or partial run returns its answer and available citations. `pi evidence` includes the underlying observations, source IDs and locators. A `needs_input` run carries a question and may include options. On the Durable runtime, use `--mode reply` for that question or `--mode steer` to supplement active work. Use `pi cancel` when asked to stop the run. Reading a failed or cancelled run still succeeds as a status operation. Inspect `data.status` for its outcome.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Command succeeded. |
| 2 | Invalid arguments, settings or upload path. |
| 3 | Service unreachable. |
| 4 | API error or invalid response. HTTP failures include `error.http_status`. |
| 5 | Ingestion rejection, failed job or unavailable job ID while waiting. |
| 6 | Ingestion wait timed out. |
