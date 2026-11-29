---
name: mma-rag
description: Use Tessmora to search multimodal evidence, generate grounded answers, run Pi research, or index user-designated files in a knowledge workspace.
---

# Tessmora knowledge workspace

Resolve `scripts/mma-rag` relative to this skill and invoke it by absolute path. It needs Python 3 and a running Tessmora API. Use `health` to check the intended workspace. The default is the source backend on port 8000. For a Docker installation, set `MMA_RAG_BASE_URL` to its published web address (usually `http://localhost:3001`). A private listener or protected Pi endpoint can use `MMA_RAG_API_TOKEN`.

## Choose the operation

- Use `kb list` and `file list --kb-id ID` to resolve catalog IDs. Keep the user's scope. With selected files in several libraries, repeat `--selected-file KB_ID FILE_ID`.
- Use `search` for evidence to inspect or synthesize yourself. Cite the returned file and observed page range or time interval. A missing locator is unknown.
- Use `ask` for Tessmora's synchronous answer. Choose `direct` for a single retrieval pass, `agent` for bounded follow-up searches, or `auto` for Tessmora to select the mode.
- Use `pi start` for an independent research task that can read originals, inspect media and calculate over tables. Inspect `pi config` for available models and runtime. Save the session, request and run IDs. Follow the existing run with `pi status` and `pi evidence`. A queued run is an acknowledgment. Report limitations for `partial` and surface the question for `needs_input`. Durable runs accept a clarification via `pi input --mode reply`.

## Add material

Create a KB or upload files when the user requests it. Use `ingest files` with the designated absolute paths and keep the returned processing IDs. On a mixed upload result, the accepted IDs are in `error.details.processing_ids`. Track those jobs before resubmitting any files. Use `ingest wait` to confirm every relevant job is `completed` before treating the new material as searchable.

Use `ingest retry` to resume an eligible job from its saved source. If the Desktop queue reports an unknown provider outcome, repeating that provider call requires explicit confirmation. Use `ingest cancel` when the user asks to stop a Desktop job.

Read the [CLI reference](references/cli-reference.md) for command examples, upload roots, credentials and exit codes.
