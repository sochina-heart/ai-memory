# Deployment, Configuration and Troubleshooting

Tool semantics and project identity are in [usage.en.md](../guides/usage.en.md) (中文版：[operations.md](operations.md)). This document uses the NAS production environment as an example: backend at `/tmp/zfsv3/sata11/18574262289/data/document/ai-memory` (systemd service `ai-memory-mcp.service`, interpreter `.runtime/venv`), static web root at `/tmp/zfsv3/sata11/18574262289/data/document/ai-memory-web` served by nginx on 8443; API / MCP still run on 8765. Substitute actual paths and addresses for other environments.

## Components

| Item | Description |
|---|---|
| Service | `ai-memory-mcp.service` (systemd, `Restart=always`, `enabled`) |
| Code | production `/tmp/zfsv3/sata11/18574262289/data/document/ai-memory/app/`, with the runtime directory alongside; `<app-dir>` below refers to it |
| Python | 3.14 (recommended in `<app-dir>/.runtime/venv`, see [pyproject.toml](../../pyproject.toml)) |
| LLM / Embedding | OpenAI-compatible endpoints; production embeds locally with `qwen3-embedding-0.6b` (1024 dims, `http://127.0.0.1:18484/v1/embeddings`), chat model `deepseek-v4.1-flash-1214` |
| Vector store | Qdrant, REST `6333` / gRPC `6334`, TLS; production `192.168.0.100:6333`, collection `ai-memory-v5` |
| Listening | default `127.0.0.1:8765`; production exposes HTTPS 8765 (API / MCP) via reverse proxy, and serves `ai-memory-web` from a separate nginx on 8443 |
| TLS | server certificate and private key paths in `AI_MEMORY_TLS_CERT` / `AI_MEMORY_TLS_KEY`; distribute the issuing CA to clients for chain verification, see [Linux integration](../guides/client-integration-linux.md) and [CLI guide](../guides/cli.md) |
| Logs | `<app-dir>/logs/service.out.log`, `logs/ai-memory-mcp.log` (daily rotation, gzip, 30 days retained by default) |

### Qdrant address

The code defaults to `127.0.0.1:6333/6334`, suitable when Qdrant runs on the same host as the memory service. For remote Qdrant, change only the IP / hostname and port; keep HTTPS + CA.

```env
AI_MEMORY_QDRANT_HTTPS=true
AI_MEMORY_QDRANT_CA=/path/to/certs/qdrant-ca.pem
AI_MEMORY_QDRANT_TLS_VERIFY_HOSTNAME=false
```

`AI_MEMORY_QDRANT_TLS_VERIFY_HOSTNAME` defaults to `true`. Setting it to `false` validates only that the certificate is issued by this CA, without checking the hostname: a certificate with a different name under the same CA is accepted. Disable only when the certificate SAN does not match `AI_MEMORY_QDRANT_HOST` and the network path is trusted. Both startup and config-page connectivity probes log a warning when disabled.

`6333/6334` use TLS. Production Qdrant is at `192.168.0.100:6333` (HTTPS) with current collection `ai-memory-v5` (1024 dims). Hybrid retrieval runs in the service and does not rely on Qdrant sparse vector slots. Startup is rejected if vector width differs from `AI_MEMORY_EMBED_DIMS`; switch `AI_MEMORY_COLLECTION` and re-ingest instead.

At startup, `AI_MEMORY_EMBED_MODEL` and `AI_MEMORY_EMBED_DIMS` are compared with the model and dimensions recorded in `data/embed.json`. If they match, the service listens directly; if they differ, or the file is missing while the collection already has points, vectors are recomputed from bodies first, then model and dimensions are written to `.env` and `data/embed.json`. Progress is in `data/reembed.json`, and restarting after an interruption resumes from remaining points; embeddings are requested in batches of 32 and written point by point. A new vector length differing from `AI_MEMORY_EMBED_DIMS` stops with an error. You can also run `python -m app.ai_memory_mcp --reembed` separately.

### Graph store (optional)

`app/graphiti_memory.py` writes to a separate graph store via `AI_MEMORY_GRAPHITI_URI`; Graphiti address, user and password are stored encrypted in the `graphiti` profile of `data/secrets.sqlite` and overlaid at startup as `AI_MEMORY_GRAPHITI_URI` / `_USER` / `_PASSWORD` / `_DATABASE`. An empty URI disables the graph channel without affecting Qdrant reads/writes.

The legacy Neo4j projection channel is retired: `secret_store`'s `neo4j` kind has `retired=True`, `export_environ()` no longer exports `AI_MEMORY_NEO4J_*`, and `graph_store`'s projection strategy is always false. The profile and ciphertext remain in `data/secrets.sqlite` — do not delete them, as rollback may need them. All graph traffic goes through Graphiti.

Already-stored originals can be reprocessed to rebuild entity edges with the same configuration (without changing Qdrant bodies):

```text
python -m app.relink
python -m app.ai_memory_mcp --relink
python -m app.relink --dead-letter
```

`--dead-letter` replays only entries in `data/graphiti-dead-letter*.jsonl` whose extraction retries were exhausted. `relink`'s protection list currently contains only the legacy collection name `ai-memory-v4`, and non-local Neo4j targets are also refused by default; the live collection is `ai-memory-v5`. Backfilling old production originals requires explicitly allowing the target in a controlled environment before running the same command.

For memories still using absolute path scopes, migrate to a remote or slug with `memory_migrate_project`; see [usage.en.md](../guides/usage.en.md).

## Local ONNX models (optional)

Reranking and injection detection both use local `onnxruntime`, never download weights, and fall back automatically when missing or unloadable (rerank returns the original RRF order; injection marks nothing). Runtime and `tokenizers` are in `pyproject.toml`, separate from AstrLink Guard's model directory.

| Purpose | Model directory and files | Default environment variables |
|---|---|---|
| Post-fusion rerank | local ONNX: `bge-reranker-v2-m3-int8/` (`model_int8.onnx`, `tokenizer.json`, `config.json`); or remote profile: `provider=moark` (Modu Ark `/v1/rerank`) or `provider=dashscope` (Alibaba Bailian `qwen3.7-text-rerank` at `https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank`) | `AI_MEMORY_ONNX_RERANK=false`, `AI_MEMORY_RERANK_PROVIDER=onnx` (`onnx` / `moark` / `dashscope`), `AI_MEMORY_ONNX_RERANK_DIR=<app-dir>/models/bge-reranker-v2-m3-int8`, `AI_MEMORY_RERANK_TIMEOUT_MS=3000`, `AI_MEMORY_RERANK_CACHE=false` (TTL default `AI_MEMORY_RERANK_CACHE_TTL=60`, entries default `AI_MEMORY_RERANK_CACHE_MAX=128`), `AI_MEMORY_RERANK_KEEPALIVE=false` |
| Injection detection (mark only) | `prompt-injection-guard-small/`: `model_quantized.onnx` (~268 MB), `tokenizer.json`, `config.json` | `AI_MEMORY_INJECTION_WRITE=false`, `AI_MEMORY_INJECTION_SEARCH=false`, `AI_MEMORY_INJECTION_DIR=<app-dir>/models/prompt-injection-guard-small` |

Place model files in `<app-dir>/models/` (or any directory pointed to by `AI_MEMORY_*_DIR`). When copying split parts from a USB drive, reassemble first:

```bash
cat model_int8.onnx.part-aa model_int8.onnx.part-ab > model_int8.onnx
sha256sum -c MANIFEST.sha256
```

Run offline validation on the target machine before enabling switches, to confirm benefit and CPU latency:

```bash
.runtime/venv/bin/python scripts/eval-rerank.py \
  --questions data/eval-questions.json \
  --model-dir <app-dir>/models/bge-reranker-v2-m3-int8
.runtime/venv/bin/python scripts/eval-injection.py \
  --model-dir <app-dir>/models/prompt-injection-guard-small
```

Rerank reports go to `data/rerank/` and injection sample reports to `data/injection/`; directories and thresholds are edited under "System settings → App config → Runtime switches → Local models", taking effect immediately on save, while `AI_MEMORY_*` env vars remain startup fallbacks. Injection detection records are in SQLite table `injection_mark` of `data/ai-memory.sqlite`, viewable via `GET /dashboard/injections` by memory id, stage and risk. Once enabled, models are warmed in the background at startup and after config reload; `memory_health.onnx` reports switches, directories, readiness/load/warmup state, calls and timeout/failure/fallback stats, and `/metrics` exposes `ai_memory_onnx_requests_total`, `ai_memory_onnx_duration_seconds_*`, `ai_memory_injection_flagged_total`. "Smart diagnostics → Rerank evaluation / Injection evaluation" reads `GET /dashboard/rerank-eval` and `GET/POST /dashboard/injection-eval` (`POST {"action":"run"}` runs now, `{"action":"save"}` changes the interval), showing latest and past reports; the page button and scheduled task share the same `data/injection/` reports.

Offline query rewrite evaluation and ablation (off by default) use `scripts/eval-rewrite.py`, with reports in `data/rewrite/`; "Smart diagnostics → Rewrite evaluation" and `GET/POST /dashboard/rewrite-eval` read/trigger the same evaluation, and the Scheduled tasks page configures toggle, interval, question count and modes (`AI_MEMORY_REWRITE_EVAL*`, off by default); the enable switch and modes are also in "Runtime switches → Query rewrite". `memory_brief` compression is in the "Brief compression" group of the same config page, off by default; quality evaluation uses `scripts/eval-brief-compress.py`, reports in `data/brief-compress/` readable via `GET /dashboard/brief-compress-eval`, with `ai_memory_brief_compress_*` metrics on `/metrics`. Skill draft enhancement is in the "Skill drafts" group (`AI_MEMORY_SKILL_DRAFT_LLM` off by default, timeout, minimum successes or retrievals, directory); model failure falls back to the verbatim draft. Scheduled generation is under "Scheduled tasks → Skill drafts" (`AI_MEMORY_SKILL_DRAFT` off by default, interval `AI_MEMORY_SKILL_DRAFT_INTERVAL` default 86400 s); the maintenance tick checks `skill_drafts.maybe_due()` and calls the existing `memory_skill_drafts`, writing unconfirmed Markdown only for workflows with ordered steps, and neither publishing a skill nor writing back to the memory store. Local small-model profiles are created under "System settings → App config → Local small models" (for `provider=onnx`, place `model_int8.onnx`, `tokenizer.json`, `config.json` in the directory; a 100–200 MB int8 model can be decoded directly by in-process `onnxruntime` without llama.cpp/Ollama; larger models use `provider=openai` pointing to a local OpenAI-compatible service). Toggle, ratio, task list, timeout, fallback and max tokens are adjusted under "Runtime switches → Local small models", taking effect immediately on save; `memory_health.small_llm` reports status and `memory_health.llm` reports unified background LLM observation (requests/outcomes, latency, tokens and fallbacks by task), with `ai_memory_small_llm_*` and `ai_memory_llm_*` on `/metrics`; evaluation regression guard metrics, thresholds and alerts are in the Metrics section below. See [usage.en.md](../guides/usage.en.md) for detailed behavior.

## Cache, queues and graph

New environments default to in-process `memory`; production currently uses Garnet for cache (prefix `ai-memory:embed` / `ai-memory:doc-embed`) and NATS for consolidation and graph queues, also switchable on the config page. The cache cap is 256 entries. Redis, Garnet, and SQLite keep a process-local LRU in front: a hit stays in this process, and a miss refills from the persistent store. Redis and Garnet write-through is asynchronous. The cache socket timeout is 1 s; the consolidation-queue Redis timeout stays 30 s because BLPOP can wait up to 20 s.

| Purpose | Options | Notes |
|---|---|---|
| Query vector cache | `memory` (default), `redis`, `garnet`, `sqlite` | Change when vectors must survive restarts. A process-local LRU sits in front of the persistent store. Garnet requires a password, see [Garnet install](garnet-install.md). SQLite uses `AI_MEMORY_SQLITE_PATH`, default `data/ai-memory.sqlite`, mode `600` |
| Consolidation queue | `memory` (default), `redis`, `nats`, `sqlite` | `nats` is a JetStream durable work queue, ack on take, preserving queued ids across restarts, see [NATS install](nats-install.md). Redis also works but is slower per id. SQLite shares the same file as the cache |

Garnet and Redis use the same command set. Do not put the cache in NATS. If the selected service is unreachable, it falls back to memory and already-stored `memory_add` calls do not fail. A cache timeout or failure falls through to the local embedder for that search instead of blocking on the remote socket. Graph uses Graphiti; Qdrant remains the source of bodies and vectors.

## Configuration

Required fields and variable defaults are in [.env.example](../../.env.example) at the repo root.

**Production runtime config is exported from the selected profiles in `data/secrets.sqlite`**: after `llm` / `embedding` / `qdrant` / `cache` / `queue` / `storage` / `app` / `runtime` profiles override, `.env` is only a local development fallback and can be empty in production. The retired `neo4j` profile remains in the database for rollback only and is no longer exported. Keys that `secret_store.export_environ()` can export need not be in `.env`; if present, they are overridden by the selected rows in the database.

Alternative cache and queue profiles (`memory` / `redis` / `sqlite`) can be seeded with `scripts/seed_cache_queue_profiles.py`: idempotent, only inserts non-default rows. Selected cache, queue and model rows take effect immediately on save: cache switches directly; queue sends new jobs to the new queue and switches consumers after the old queue drains; model hot-swaps endpoint addresses, keys and LLM model name only, while embedding model or dimension changes still require a restart and vector rebuild. Qdrant, storage, backup and similar config require a restart.

Runtime switches (redaction policy, review queue, retrieval tuning, scheduled tasks, request and log settings) are edited under "Service config" on the page, most taking effect on save; redaction policy, backup interval and CORS origins still require a restart. Recall evaluation is under "Scheduled tasks → Recall evaluation", off by default, with toggle, interval and question count in the dialog. When on, it re-runs questions already in `data/eval-questions.json` without regenerating them; generation uses `scripts/eval-recall.py` or `POST /dashboard/eval-recall` with `generate`, using the "evaluation generation" model selected on the Models page or the default chat model. Each successful generation and scoring archives a question set / report to `data/questions/<id>.json` and `data/reports/<id>.json`; `GET /dashboard/eval-recall/questions` and `/runs` list archived ids, times and files, and failures are not archived. Scores for the same question set across runs are read from `/dashboard/eval-recall/runs`. If `memory_feedback` marks `wrong` with a retrieval query, that query passes credential checks and is written to `eval_feedback_case`, keeping at most 200 rows; the frozen question set is untouched. After a successful scoring run or a scheduled/manual "Negative feedback regression" run, `data/eval-feedback-report.json` is written and the API returns only counts and scores. Recall evaluation endpoints: `GET /dashboard/eval-recall` returns the latest `report`, `history`, `feedback` and `running`/`phase`; `GET /dashboard/eval-recall/runs` returns archived scoring summaries; `GET /dashboard/eval-recall/questions` returns question-set archive metadata; `POST /dashboard/eval-recall` supports `{"action":"run"}` / `generate` / `save`. Per-question details and question bodies are not returned by the API. After changing `AI_MEMORY_BACKUP_AT` / `AI_MEMORY_BACKUP_INTERVAL`, the page prompts for a backup-thread restart. Field grouping and validation follow the config page.

Periodic task intervals add a priority-ordered stagger offset (`app/schedule_plan.py`): the step between adjacent jobs comes from the runtime switch `AI_MEMORY_STAGGER_MINUTES` (default 10 minutes, range 0–1440, editable at the top of the Scheduled tasks tab and in runtime switches; applied live on save). Higher-priority tasks are scheduled first, the page shows "staggered +N min" in `cadence`, and `next_at`, due checks and the maintenance tick share the same offset so multiple daily/hourly tasks do not start simultaneously. If a collision still occurs in the same minute, `/dashboard/schedules` shifts lower-priority tasks forward by one stagger step for display; fixed clock times for daily summary and daily backup are preserved and not staggered. `GET /dashboard/schedules` also returns `stagger.value` / `stagger.field`, and `POST /dashboard/schedules` accepts `{"key":"stagger","values":{"stagger_minutes":10}}` to save the step.

The "Adjust" dialog under "System settings → Scheduled tasks" has two tabs: Settings and Run history. Settings changes the toggle and parameters; Run history lists that task's past runs newest first. After each run (scheduled or manual, success or failure) only one file `data/<task english name>/<auto increment>.json` is written with `{id, job, label, at, ok, text, stats}`; the latest 2000 files per task are kept, and SQLite `schedule_run` is no longer duplicated. `GET /dashboard/schedules/logs?key=<task>&limit=100` and `GET /dashboard/schedules/log?key=<task>&id=<id>` feed the page.

"Service health check" under "System settings → Scheduled tasks" periodically calls `memory_health`, at `AI_MEMORY_HEALTH_CHECK_INTERVAL` (default 3600 s, range 60–31622400, hot reload), with the first run waiting one interval after startup, plus "Run now" in the dialog. Results go to `data/health_check/<id>.json` (`stats` holds the full `memory_health` payload); `GET /dashboard/health-check` returns `interval`, `latest` and `history`, and `POST /dashboard/health-check` (`{"action":"run"}`) runs immediately and returns the same structure plus `ran`; missing config or a `memory_health` error is recorded as failure.

"Negative feedback regression" under "Scheduled tasks" independently scores questions in `eval_feedback_case` at `AI_MEMORY_EVAL_FEEDBACK_INTERVAL` (default 3600 s, range 60–31622400, hot reload), with the first run waiting one interval after startup and "Run now" in the dialog; a successful recall evaluation also triggers one run automatically. `GET /dashboard/eval-feedback` returns `interval`, `count`, `report`, `latest` and `history`, and `POST /dashboard/eval-feedback` (`{"action":"run"}`) runs immediately and returns the same structure plus `ran`; with no regression questions it succeeds with "0 regression questions", and with questions but failed scoring it records failure.

Scheduled tasks under "Smart diagnostics" (`/diagnostics`) are all off by default; the maintenance tick checks each `maybe_due()`, and manual runs use "Run now" on the Scheduled tasks page or the corresponding `POST` endpoints:

- **Answer-level evaluation**: `AI_MEMORY_EVAL_ANSWER` default false, interval `AI_MEMORY_EVAL_ANSWER_INTERVAL` (default 86400 s, range 3600–31622400), question count `AI_MEMORY_EVAL_ANSWER_LIMIT` (default 30, range 1–100), top K `AI_MEMORY_EVAL_ANSWER_TOP_K` (default 5, range 1–10). Reads only `data/eval-questions.json`; reports go to `data/eval-answer/answer-*.json` and `latest.json`, without changing the recall baseline. `GET/POST /dashboard/eval-answer`.
- **Retrieval gap clustering**: `AI_MEMORY_GAP_CLUSTER` default false, interval `AI_MEMORY_GAP_CLUSTER_INTERVAL` (default 86400 s), lookback `AI_MEMORY_GAP_CLUSTER_DAYS` (default 30 days), sample cap `AI_MEMORY_GAP_CLUSTER_LIMIT` (default 100, range 10–500). Reads redacted queries from `retrieval_gap`, writes reports to `data/gap-clusters/clusters-*.json` and `latest.json`, falling back to rule-based grouping on model failure. `GET/POST /dashboard/gap-clusters`; with `AI_MEMORY_GAP_CLUSTER_DRAFT` (off by default) enabled, `POST /dashboard/gap-clusters/draft` / `revoke` (or `action=draft|revoke`) manually generates or revokes staging candidate drafts via `memory_add` with `source=gap_cluster`, `staging=true`, entering the review queue and excluded from default search/brief until accepted.
- **Conflict and invalidation suggestions**: `AI_MEMORY_CONFLICT_REVIEW` default false, interval `AI_MEMORY_CONFLICT_REVIEW_INTERVAL` (default 86400 s), cap `AI_MEMORY_CONFLICT_REVIEW_LIMIT` (default 20 pairs, range 1–100). Candidate pairs come from pending near-duplicates and textually similar cross-layer pairs within the same scope; reports go to `data/conflicts/conflict-*.json` and `latest.json` and are attached to the memory inspection report's `conflicts` field. `GET /dashboard/conflict-review?report=<archive filename>` reads historical reports; by default only human confirmation via `POST /dashboard/conflict-review/decide` on `supersede` / `stale` marks the invalidated side `superseded_by` + `invalid_at`. Batch confirmation uses `POST /dashboard/conflict-review/decide-batch`: anything other than `confirm: true` returns the impact list only, and a drop side that is still an eval gold, or a question file that cannot be checked, is refused. With `AI_MEMORY_AUTO_APPLY_CONFLICT` on (off by default), a score of at least `AI_MEMORY_AUTO_APPLY_CONFLICT_CONFIDENCE` (default 0.8) may auto-confirm when the drop side is not core, protected, or private. With `AI_MEMORY_CONFLICT_ARCHIVE_LOW` on (off by default), each pass dismisses undecided suggestions below the matching threshold and undecided suggestions with a hidden side: near-duplicate cosine below `AI_MEMORY_CONFLICT_ARCHIVE_LOW_SCORE` (default 0.8), cross-layer word overlap below `AI_MEMORY_CONFLICT_ARCHIVE_LOW_LAYER_SCORE` (default 0.5); dismissal does not change memories. Decided pairs and pairs with a hidden side are skipped on the next pass. Core slots or protected memories are refused; `decision=revoked` revokes only confirmed invalidations, restoring fields and cache with a `conflict_revoke` audit; decisions are written to `data/conflicts/decisions.json` and logged in `memory_audit`.
- **Tag and category suggestions**: `AI_MEMORY_TAG_SUGGEST` default false, interval `AI_MEMORY_TAG_SUGGEST_INTERVAL` (default 86400 s, range 3600–31622400), cap `AI_MEMORY_TAG_SUGGEST_LIMIT` (default 30, range 1–200). The maintenance tick checks `tag_suggest.maybe_due()`; it scans untagged visible memories (skipping private, hidden, core slots, daily summaries, document chunks and already tagged entries), model or parse failures go to the run report's `failures` without marking the memory seen, no-change answers are recorded as `no_change` and marked seen, and the same signature is not sent to the model again. Suggestions accumulate in `data/tag-suggest/suggestions.json`, each run reports to `data/tag-suggest/tag-suggest-*.json` and `latest.json`, decisions go to `data/tag-suggest/decisions.json`; completion writes `data/tag_suggest/<id>.json` and logs `tag suggest done ...`. `GET /dashboard/tag-suggest?report=<archive filename>` reads results, `POST /dashboard/tag-suggest` accepts `action=run|save`; human decisions go to `POST /dashboard/tag-suggest/decide` (`accepted|dismissed|revoked`): accepting updates `tags` / `category` under the write lock and logs `tag_suggest_accepted` in `memory_audit`, revoking restores original values (deleting keys that did not exist) and logs `tag_suggest_revoked`, dismissing only logs `tag_suggest_dismissed`; it refuses when the body changed, the memory is hidden, or tags/category were already modified.
- **Entity alignment suggestions**: `AI_MEMORY_ENTITY_ALIGN` default false, interval `AI_MEMORY_ENTITY_ALIGN_INTERVAL` (default 86400 s, range 3600–31622400), cap `AI_MEMORY_ENTITY_ALIGN_LIMIT` (default 20 pairs, range 1–100). The maintenance tick checks `entity_align.maybe_due()`; it reads Graphiti `Entity` names and summaries with one fixed read-only Cypher (up to 500 entities), screens pairs by name similarity and calls the chat model (task `entity_align`); names already in an alias and pairs with a recorded decision are not asked again, `ignore` answers are recorded as `ignored` and marked seen, failures or unparseable answers go to `failures` without marking seen. Suggestions accumulate in `data/entity-align/suggestions.json`, each run reports to `data/entity-align/entity-align-*.json` and `latest.json`, decisions go to `data/entity-align/decisions.json`; completion writes `data/entity_align/<id>.json` and logs `entity align done ...`. An unconfigured or unreachable graph fails the whole pass. `GET /dashboard/entity-align?report=<archive filename>` reads results, `POST /dashboard/entity-align` accepts `action=run|save`; human decisions go to `POST /dashboard/entity-align/decide`: accepting only calls `entity_admin.save_alias` to write `entity_alias` (refused when the alias already points elsewhere or already points to the canonical name); both `alias` and `review` rows can be confirmed; revoking restores the previous alias (deleting the row when there was none), never edits the graph, merges or deletes entities. The master switch `AI_MEMORY_ADVISORY_AUTO_APPLY` auto-confirms only `alias`; `AI_MEMORY_AUTO_APPLY_ENTITY_REVIEW` (off by default) auto-writes an alias for `review` rows whose name similarity clears the bar; accept, dismiss and revoke are written to SQLite `entity_audit` (`GET /dashboard/entities` returns the latest 30 rows in `audits`).
- **Privacy suggestions**: `AI_MEMORY_PII_SUGGEST` default false, interval `AI_MEMORY_PII_SUGGEST_INTERVAL` (default 86400 s, range 3600–31622400), cap `AI_MEMORY_PII_SUGGEST_LIMIT` (default 30, range 1–200). The maintenance tick checks `pii_suggest.maybe_due()`; it regex-scans project-scoped visible memories (`policy.pii_spans`: email / phone / id_card) and queues one `tool=pii` review row per hit, writing reports to `data/pii-suggest/` with ids and per-kind counts only, completion to `data/pii_suggest/<id>.json` and `pii suggest done ...` logs; same-signature memories, existing `pii` rows and existing pending rows of other tools are skipped/counted. `GET /dashboard/pii-suggest?report=<archive filename>`, `POST /dashboard/pii-suggest` (`action=run|save`); decisions use the existing `POST /dashboard/review-queue` (accept writes `sensitivity=private` under the write lock, adds a default 90-day expiry when missing and audits `pii_private_accepted`; global or hidden memories are refused; reject audits `pii_private_rejected`). `review_queue.held_ids` excludes `tool=pii`, so pending rows never hide a memory from retrieval. PII redaction has its own switch, `AI_MEMORY_PII_REDACT` (default false, hot reload): `policy.screen(..., pii=True)` adds `PII_RULES` (email / phone / id_card) to the credential pass with the same `[REDACTED:kind]` and `secret_ref` conventions; Guard models carrying `PII_MODEL_KINDS` labels are recognized via `detect_pii`.
- **Fact consistency audit**: `AI_MEMORY_FACT_AUDIT` default false, interval `AI_MEMORY_FACT_AUDIT_INTERVAL` (default 86400 s, range 3600–31622400), cap `AI_MEMORY_FACT_AUDIT_LIMIT` (default 30, range 1–200). The maintenance tick checks `fact_audit.maybe_due()`; it scans visible, non-private `source=distilled_fact` / `kind=fact` memories, reads the source text via `episode_id` and checks it (`consolidate.grounded_in` substring match settles `grounded`; otherwise the chat model, or the routed local small model when task name `fact_audit` is in `AI_MEMORY_SMALL_LLM_TASKS`, returns a verdict and score), and for suspect facts (below 0.5 or `unsupported`) writes payload `fact_audit=suspect` / `fact_audit_score` / `fact_audit_reason` / `fact_audit_at` under the write lock plus one `tool=fact_audit` review row without editing, hiding or deleting anything; model or parse failures go to `failures` without marking the fact seen and retry next pass. Reports go to `data/fact-audit/` (`fact-audit-*.json` and `latest.json`), seen signatures to `state.json`; completion writes `data/fact_audit/<id>.json` and logs `fact audit done ...`. `GET /dashboard/fact-audit?report=<archive filename>`, `POST /dashboard/fact-audit` (`action=run|save`); decisions use `POST /dashboard/review-queue`: accept clears the marker and records one useful (`fact_audit_accepted`), reject keeps the marker and records one wrong (`fact_audit_rejected`), audit tool `fact_audit`; `review_queue.held_ids` excludes `tool=fact_audit` so pending rows never hide a memory from retrieval. Report/state files and thread lifecycle live in the shared `app/advisory_task.py`.
- **Retrieval parameter tuning**: `AI_MEMORY_TUNING_SUGGEST` default false, interval `AI_MEMORY_TUNING_SUGGEST_INTERVAL` (default 86400 s, range 3600–31622400), cap `AI_MEMORY_TUNING_SUGGEST_LIMIT` (default 8 configs, range 1–50). The maintenance tick checks `tuning_suggest.maybe_due()`; it reads the frozen `data/eval-questions.json` (missing file fails cleanly with "还没有题面，先造题"), reuses `scripts/eval-recall.py`'s `_evaluate` / `_metrics` over hybrid search (`limit=5`), runs the current-values baseline first and then one-factor candidates, writing `data/tuning-suggest/tuning-suggest-*.json` and `latest.json` (`baseline` / `candidates` / `recommendation` / `reason` / `regressions` / `failures`). A recommendation must pass `app.eval_regression.thresholds()` and have strictly higher top1 (or tie top1 with higher recall@5); baseline regressions against the previous report's baseline go to `regressions` and call `metrics.record_eval_regression("tuning_suggest", ...)`. The task itself never changes runtime values; `POST /dashboard/tuning-suggest` (`action=apply`, `name` = candidate) writes the knobs into the `retrieval` profile (creating `default` when none is selected), hot-applies through `secret_store.overlay_process_environ()` + `rt.reload_operator_switches()`, records the decision and prior values in `data/tuning-suggest/decisions.json` (last 50 history entries), and `action=revert` restores the prior values; `GET /dashboard/tuning-suggest?report=<archive filename>`, `POST` also accepts `action=run|save`; completion writes `data/tuning_suggest/<id>.json` and logs `tuning suggest done ...`.
- **Gap questions**: `AI_MEMORY_GAP_QUESTIONS` default false, interval `AI_MEMORY_GAP_QUESTIONS_INTERVAL` (default 86400 s, range 3600–31622400), cap `AI_MEMORY_GAP_QUESTIONS_LIMIT` (default 10 clusters, range 1–50). The maintenance tick checks `gap_questions.maybe_due()`; it reads `data/gap-clusters/latest.json` (missing or empty fails with "还没有缺口聚类报告，先运行缺口聚类"), takes the top N clusters and asks the chat model (task name `gap_questions`, eligible for `AI_MEMORY_SMALL_LLM_TASKS` routing) for 1–3 questions per cluster; questions and reasons are checked with `policy.contains_secret` / `policy.contains_pii`. Model or parse failures fall back to a rule template and go to `failures`. Successful answers are cached by cluster signature in `data/gap-questions/cache.json` (up to 500 entries); reports go to `data/gap-questions/gap-questions-*.json` and `latest.json` (`questions` / `failures` / `meta`), and `snapshot()` adds an `export` Markdown list. `GET /dashboard/gap-questions?report=<archive filename>`, `POST /dashboard/gap-questions` (`action=run|save`); it connects no Qdrant client, writes no memory and does not touch retrieval; completion writes `data/gap_questions/<id>.json` and logs `gap questions done ...`. Reports, state and thread lifecycle reuse `app/advisory_task.py`.
- **Cross-project transfer suggestions**: `AI_MEMORY_CROSS_SCOPE` default false, interval `AI_MEMORY_CROSS_SCOPE_INTERVAL` (default 86400 s, range 3600–31622400), cap `AI_MEMORY_CROSS_SCOPE_LIMIT` (default 20, range 1–100). The maintenance tick checks `cross_scope.maybe_due()`; it scans tagged project-scoped visible memories in Qdrant (skipping private, hidden, core slots, summaries/documents, staged entries and `source=cross_scope`; categories gotcha / decision / workflow / preference / lesson / fact), ranks cross-project source/anchor pairs by shared-tag Jaccard score, and asks the chat model (task name `cross_scope`, eligible for `AI_MEMORY_SMALL_LLM_TASKS`) for `suggest` / `ignore` with a reason screened for credentials and PII. Signatures go to `seen`; model/parse failures go to `failures` without marking seen. Suggestions accumulate in `data/cross-scope/suggestions.json`, reports in `data/cross-scope/cross-scope-*.json` and `latest.json`, decisions in `decisions.json`, state in `state.json`; completion writes `data/cross_scope/<id>.json` and logs `cross scope done ...`. `GET /dashboard/cross-scope?report=<archive filename>`, `POST /dashboard/cross-scope` (`action=run|save`), decisions via `POST /dashboard/cross-scope/decide`: accepting verifies the source is unchanged, writes it into the target project with `staged=true`, `source=cross_scope`, `provenance_writer=dashboard` and queues a `tool=cross_scope` review row (audit `cross_scope_accepted`); revoking deletes the candidate unless already accepted in review (audit `cross_scope_revoked`); dismissing only records `cross_scope_dismissed`. Pending `tool=cross_scope` rows follow the normal review gate (the candidate is staged anyway); review accept/reject uses the existing `POST /dashboard/review-queue` (useful clears staging / wrong). Reports and state reuse `app/advisory_task.py`.
- **Query rewrite evaluation**: `AI_MEMORY_REWRITE_EVAL` default false, interval `AI_MEMORY_REWRITE_EVAL_INTERVAL` (default 86400 s, range 3600–31622400), question count `AI_MEMORY_REWRITE_EVAL_LIMIT` (default 200, range 1–200), modes `AI_MEMORY_REWRITE_EVAL_MODES`. Trigger conditions match the product path, falling back to the original query when rewritten search is empty/fails/times out; reports go to `data/rewrite/rewrite-*.json` and `latest.json`, `GET/POST /dashboard/rewrite-eval`.
- **Injection evaluation**: `AI_MEMORY_INJECTION_EVAL` default false, interval `AI_MEMORY_INJECTION_EVAL_INTERVAL` (default 86400 s, range 3600–31622400); reuses `scripts/eval-injection.py`, reports go to `data/injection/`, independent of injection write/search switches and writing no memories; `GET/POST /dashboard/injection-eval`.
- **AI decision summary**: `AI_MEMORY_AI_DECISION` default false, interval `AI_MEMORY_AI_DECISION_INTERVAL` (default 86400 s, range 3600–31622400), at most `AI_MEMORY_AI_DECISION_LIMIT` (default 30, range 1–200) auto-applies per pass, confidence bar `AI_MEMORY_AI_DECISION_CONFIDENCE` (default 0.8). The maintenance tick checks `ai_decision.maybe_due()`. The job reads the latest triage, tag, entity-align, cross-scope, dedupe pre-review and conflict results; reports go to `data/ai-decision/`. Only low-impact items at or above the bar are applied through each task's `decide()` or `review_api.decide()`. Clearing staging, invalidating and merging stay on the review list. The job does not turn on per-task auto-apply switches. `GET/POST /dashboard/ai-decision` (`action=run|save`, `?report=<archive filename>`). Review-triage LLM review is `AI_MEMORY_TRIAGE_LLM_REVIEW` (off by default); when on, only rule-unclear `hold` / low-confidence `suggest` rows go to the model, and failure falls back to the rule verdict.
- **Skill drafts**: `AI_MEMORY_SKILL_DRAFT` default false, interval `AI_MEMORY_SKILL_DRAFT_INTERVAL` (default 86400 s, range 3600–31622400). The maintenance tick checks `skill_drafts.maybe_due()`; with no prior run the first tick is due. The job calls the existing `memory_skill_drafts` and writes unconfirmed Markdown under `data/skill-drafts/` for workflows with zero failures, enough successes or retrievals, and ordered steps in the text. One-line conventions, gotchas, and preferences stay out. Nearby workflows in the same project become one draft. Files already marked `confirmed: true` are left alone, nothing is written back to the memory store, and no skill is published. Completion writes `data/skill_draft/<id>.json`. The review-page Generate button and MCP `memory_skill_drafts` can still run immediately.

The four AI automation capabilities above (`AI_MEMORY_TRIAGE_LLM_REVIEW`, the four `AUTO_APPLY_*` switches and `AI_MEMORY_AI_DECISION`) default to off in code; on 2026-12-24 22:44 they were enabled in the NAS production runtime switches through the config API and applied live (`restart_required=false`), including automatic dedupe merging and conflict invalidation. To roll back, set those fields back to `false` in the `default` runtime profile or restore `data.bak-20261224-222814/secrets.sqlite`.

Execution records for these tasks go to `data/eval_answer/`, `data/gap_cluster/`, `data/conflict_review/`, `data/rewrite/`, `data/injection/` respectively, keeping the latest 2000 per task like other scheduled tasks. `GET /dashboard/schedules` reports `running` while a background task runs. After recall, answer-level, query rewrite or brief compression evaluations complete, the regression guard is called automatically (`data/eval-guard/latest.json`, `data/eval-guard/baselines.json`); thresholds and alerts are in the Metrics section below.

## Request records and review queue

`GET /dashboard/client-nodes` is a read-only client node listing. Data comes from `X-AI-Memory-Node` / `X-AI-Memory-CLI-Version` headers attached by the CLI to existing MCP requests and stored in the `client_node` table of `data/ai-memory.sqlite` (one row per machine, overwritten by machine ID). Missing or invalid headers are discarded, and a write failure never changes the MCP response. Supports `node`, `outdated=all|yes|no`, `expired=all|yes|no` filters and `page` / `page_size` (default 10, max 200); `outdated` compares against the server's current `cli_bootstrap` version and is `null` when unreadable; nodes unseen for 7 days get `expired=true` but stay listed. Only the admin token may call it; scoped read/write tokens are refused. The read-only frontend page "Run monitoring → Client nodes" (`/nodes`) never shows tokens, certificates, or client configuration.

The frontend is in `web/` (Vite + React). For development, run `npm run dev` in `web/`; Vite proxies `/activity` and `/dashboard` to the backend; build output goes to `web/dist`, hosted on the same port by the backend locally / in containers. Production does not put pages on 8765: `scripts/deploy-frontend.sh` builds and backs up the remote old version, then uploads only static files to `ai-memory-web` served by nginx on 8443; target host, port and directory can be overridden with `DEPLOY_HOST` / `DEPLOY_PORT` / `WEB_ROOT`, and when the local system ssh_config has broken permissions set `SSH_CONFIG=/dev/null` to pass `-F` to ssh/scp. Styles live in `web/src/styles.css`; the default 7 themes live in `web/themes/<id>.css` with the catalog in `web/themes/index.json`, are loaded on demand and switch semantic CSS variables via `html[data-theme]`, with the choice saved in browser `localStorage` as `ai-memory.theme` (custom themes: see `web/themes/README.md`; the deploy script uploads the CSS files and `index.json` under `web/themes` and backs up remote `themes/`); buttons, inputs, custom selects and filter bars share a consistent sizing rhythm; tags, badges, disabled states and secondary text also use theme variables rather than hardcoded light colors. UI copy is trimmed with field explanations moved into input placeholders, merged tab pages share one tab-strip plus 14px spacing rhythm, and after deployment verify artifacts against the asset hashes referenced by remote `index.html`. The endpoint is `GET /activity/api?day=YYYY-MM-DD`, requiring the same Bearer as `AI_MEMORY_ACCESS_TOKEN` when configured; when opened from another origin, that origin must be listed in `AI_MEMORY_ACTIVITY_ORIGINS`. Records start from new calls after enabling activity logging; old logs are not backfilled, and memory bodies, queries and trajectories are not stored. When credentials are replaced, the row carries `redacted: true` and a `redactions` count; that day's `summary.redacted` is the total count.

`GET /dashboard/feedback` aggregates `cite_count` (`useful`) and `reject_count` (`wrong`) from `memory_feedback` by scope, returning counts only, no bodies or ids; scan failure returns 503 `feedback scan failed`.

`GET /dashboard/search-gaps` reads `retrieval_gap` in `data/ai-memory.sqlite`: a row is written when a successful `memory_search` returns empty or its top score for that mode is below threshold (`AI_MEMORY_GAP_COSINE_MIN` for semantic; `AI_MEMORY_GAP_RRF_MIN` for hybrid / keyword, or only empty results when unset). Fields include query, scope, time, `kind` (`empty` / `low_score`), `mode`, `top_score`; queries are redacted first, and fully rejected ones are left empty and marked `redacted`. Fully rejected rows carry `query_state` (`stored` / `redacted` / `rejected`), `query_len`, `query_flags` (`cjk` / `url` / `path` / `code` / `digits`), with no original text. Optional filters: `tool`, `kind`, `mode`, `project`, `scope_id`, `state`. The legacy `user_id` query parameter is still accepted and returns the same rows.

`review_item` and `review_archive` live in the same database. distill, evolve, daily summary and absorb decide whether to queue via "Review scope" (`AI_MEMORY_REVIEW_SCOPE`, default `low_trust`); rows do not store bodies. `GET /dashboard/review-queue` orders by `updated_at` descending, with `tool`, `status`, `project`, `scope_id` filters (legacy `user_id` still accepted); `POST /dashboard/review-queue` submits `memory_id` and `decision` (`accept` calls `memory_feedback(useful)`, `reject` calls `memory_feedback(wrong)`). Pending items older than `AI_MEMORY_REVIEW_TTL_HOURS` (default 24) move automatically to `review_archive`, managed via `GET /dashboard/review-archive`, `POST /dashboard/review-archive/restore`, `POST /dashboard/review-archive/forget`. When `AI_MEMORY_REVIEW_GATE` is on, `pending` and `rejected` are excluded from default retrieval.

Memory governance scripts are read-only by default. `scripts/eval-recall.py affected|remap|validate|rollback` syncs question gold ids: `remap` is dry-run by default, and `--apply` writes a timestamped backup before an atomic replace; questions and the abstain set stay unchanged. `scripts/scope-govern.py` inventories `workdir` / `demo` / `soft` by default; writing the live store requires `--apply --confirm --map-file`. `scripts/conflict-batch.py` only lists conflict suggestions by default, and writes also require `--apply --confirm`. Review batches can preview with `ai-memory review approve/reject --dry-run`. These scripts change memory metadata or the question file only; they do not delete disks or any directory. The 2027-01-01 machine-id stock replacement changed only Qdrant payload `source`: a collection snapshot `ai-memory-v5-1681968102773400-2026-12-31-16-16-43-6.snapshot` was created first, then remaining `ws-win32-wrathfist` tags were replaced with the new Windows id. Roll back from that snapshot; do not delete directories.

Existing near-duplicates do not enter `review_item`. On the review page's "Mergeable" tab, first call `POST /dashboard/dedupe-candidates` with `action=scan`, which writes only a report under `data/dedupe/`; after reviewing, use `action=store` to write `dedupe_candidate`. Merging invalidates the unselected entry without deleting the point. `action=pre_review` starts background AI pre-review, asking the current chat model for `merge` / `dismiss` / `review` suggestions per pair and writing `data/dedupe/pre-review-*.json`, `pre-review-latest.json` and `data/dedupe-review-state.json`; the `pre_review` field of `GET /dashboard/dedupe-candidates` returns the latest result, schedule toggle/interval and `history` run records (from `schedule_state`'s `dedupe_review`). Pre-review does not change memories or candidate status by default; the page displays suggestions. With `AI_MEMORY_AUTO_APPLY_DEDUPE` on (off by default), a `merge` whose cosine clears the bar and whose sides are not core, protected, or private may merge automatically. Model failure or unparseable output falls back to `review` for that pair. The CLI is `python scripts/dedupe_backfill.py`, dry-run by default. Confirm separately before running scans or merges against production.

"Scheduled tasks → Existing near-duplicates" is on by default at `AI_MEMORY_DEDUPE_SCAN_INTERVAL` (default 86400 s, range 3600–31622400, hot reload), with the first run waiting one interval after startup and "Run now" in the dialog. Run now scans in the background and `POST /dashboard/schedules/run` returns "scan started" immediately; `data/dedupe_scan/<id>.json` is written when done, and `running` is true during the scan in `GET /dashboard/schedules`. Each round scans the whole store, writes a report and adds candidates; merged or dismissed pairs are not reopened. `AI_MEMORY_DEDUPE_AUTO_MERGE` is off by default; when enabled it auto-hides only pending `contains` pairs with an explicit keep suggestion, both sides still visible, and neither side a core slot or protected memory.

"Scheduled tasks → Near-duplicate AI pre-review" is off by default at `AI_MEMORY_DEDUPE_REVIEW_INTERVAL` (default 86400 s, range 3600–31622400, hot reload). Like `dedupe_scan`, the maintenance tick checks `dedupe_review.maybe_due()`; when enabled with no history, the first tick is due, then checks at the interval and starts only when pending pairs exist. Run status is in `GET /dashboard/schedules`'s `running`; completion or failure writes `data/dedupe_review/<id>.json` and logs `dedupe pre-review done ...` or a failure line.

`memory_import_transcripts` reads local Claude Code / Codex transcripts; raw conversations are not stored, and extracted facts go through `memory_absorb` (`kind=fact`, `provenance_writer=import`, source `import:transcript`), low trust and into staging by default. `dry_run=true` still calls the extraction model but writes nothing; each file reads the last 512 KiB first, then keeps the last 20000 characters; texts shorter than 120 characters are skipped; at most 100 files per call; only paths inside the roots configured in `AI_MEMORY_TRANSCRIPT_ROOTS` (default: user HOME) are allowed, and path or symlink escapes are rejected; responses and logs contain no conversation bodies.
`memory_import_git` is off by default (`AI_MEMORY_GIT_IMPORT`, hot-switchable under runtime switches → Memory and retrieval). When enabled it accepts client-supplied commit JSON (object or array; `message` required, optional `diff` / `diff_summary` and `sha`); each commit renders as `commit: <sha>` + `diff summary:` (first 4000 chars) + `commit message:` (first 2000 chars), with the diff before the message so absorb's trailing 20000-character truncation keeps the message; rendered text shorter than 120 characters is skipped. Text goes through `app.import_support.absorb_import` (`memory_absorb`, `source=import:git`, `provenance_writer=import`, the same low-trust contract as transcript import), so extracted facts stay in staging and enter the review queue (tool `absorb`) where decisions use the existing `POST /dashboard/review-queue`. `dry_run=true` still calls the extraction model but writes nothing and returns counts only; the service never fetches a repository; one failing commit is skipped; at most 50 commits per call (`truncated=true` when more remain). Registered as the MCP tool `memory_import_git(commits, project=None, dry_run=False)`; responses and logs contain no commit bodies.
`memory_digest(project=None, include_global=True, limit=80, refresh=False)` (MCP tool, off by default under `AI_MEMORY_DIGEST`): when enabled it reads scope memories (`memory_list` pages, `limit` clamped 10–200, skipping staged / private) plus optional Graphiti entities (via `entity_align._fetch_entities()`; unavailable graph degrades to empty with `graph.note`), calls the chat model (task name `digest`, eligible for `AI_MEMORY_SMALL_LLM_TASKS`) for summary / decisions / pitfalls / environment / entities, requires filtered valid `memory_ids` on every item and screens generated text for credentials and PII. Cache keys include project, switches, limit and `rt.cache_epoch()` (bumped by every `_invalidate_brief_cache`), bounded by `AI_MEMORY_DIGEST_TTL` (default 300 s, 0 disables TTL) and 64 entries. When disabled, Qdrant is unavailable, reading fails, fewer than 2 memories exist, or the model/parse fails, it falls back to `memory_brief` with `fallback=true` / `digest_reason`. Writes nothing and leaves default brief and retrieval untouched; switch lives under runtime switches → Memory and retrieval, hot reload.

## What is in the service logs

One info line per tool call: `<tool> ok=True count=N elapsed_ms=X`; failures append `error=<short code>` at the end, e.g. `memory store is busy, retry shortly`. Error strings are server-generated, contain no bodies, and are truncated to 200 characters. Successful `memory_search` adds `memory_search <mode> timing embed_ms=… query_ms=… payload_ms=… stamp_ms=… rerank_ms=… inject_ms=… rewrite_ms=…`, where `query_ms` is vector `points/query` (already including payload in this response), `payload_ms` counts only a second retrieve for BM25 or entity hits, and `stamp_ms` is the post-hit access write-back. `rerank_ms`, `inject_ms`, and `rewrite_ms` are 0.0 when that capability is off. Successful `memory_add` adds `memory_add timing exact_ms=… embed_ms=… lock_ms=… near_ms=… upsert_ms=…`, where `exact_ms` is the exact-dedupe scroll (both outside and inside the lock), `near_ms` is the near-duplicate query, and `upsert_ms` is the `wait=true` write. These numbers are not returned to tool callers.

- `write lock slow scope=<function> waited=<seconds>`: someone queued for the write lock beyond `AI_MEMORY_WRITE_LOCK_WARN_S`; `write lock timeout` when it cannot be acquired.
- `auth rejected code=401|403|429 ip=<ip> path=<path> reason=missing_bearer|bad_token|previous_token_expired|rate_limited|ip_denied|ip_not_allowed suppressed=<n>`: one line per second, with `suppressed` counting folded entries.
- Fallback exception traces are logged only with `AI_MEMORY_LOG_LEVEL=DEBUG`: `ftp quit failed`, `ftp cwd / failed`, `core block unavailable`, `nats close failed`. These do not affect the main flow; leave DEBUG off normally.

## Document ingestion

The `parser` profile in `data/secrets.sqlite` decides how Markdown is chunked:

| Field | Value |
|---|---|
| `strategy` | `heading` (default, by heading), `fixed` (fixed length), `code-aware` (avoid splitting code blocks) |
| `doc_dir` | an existing absolute path readable by the service user; files escaping via symlinks are skipped |

Not configuring `doc_dir` affects only document ingestion, not service startup; `bootstrap()` registers built-in strategies and selects `heading`. Saving on the config page immediately calls `_reload_parser()`, retaining the old config if the directory is invalid. You can also run `scripts/seed_doc_parser_profile.py <absolute directory>` to write the selected profile (idempotent, directory must exist).

Markdown parsing depends on `markdown-it-py`, `mdit-py-plugins`, `mdurl`, all in `uv.lock`; chunk packaging runs in the in-process extension `ai_memory_document`, built into the venv as described in the README. Written memories carry `document_path` provenance, and chunks generate `provenance_ref` as `path#heading#index`; scan history is at `GET /dashboard/doc-ingests`, individual entries at `GET /dashboard/doc-ingests/{id}`, using `AI_MEMORY_ACCESS_TOKEN`.

## Local development

Rust toolchain is needed to build three in-process extensions: tokenization and BM25 in `ai_memory_retrieval`, document chunking in `ai_memory_document`, and SM3 / SM4 for the legacy secret store in `ai_memory_gm` (see [README](../../README.md)).

```bash
uv python install 3.14.10
uv sync
uv pip install 'maturin>=1.8,<2'
.venv/bin/maturin develop --release --manifest-path native/ai_memory_retrieval/Cargo.toml
.venv/bin/maturin develop --release --manifest-path native/ai_memory_document/Cargo.toml
.venv/bin/maturin develop --release --manifest-path native/ai_memory_gm/Cargo.toml
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
```

Unit tests do not connect to Qdrant or call an LLM. Integration tests hit a dedicated collection (`ai-memory-v4-test` by default, must have `*_test` suffix) and never touch production; vectors use deterministic fake embeddings with no quota consumption. The live collection `ai-memory-v5` has 1024 dims (`qwen3-embedding-0.6b`); to align with production, explicitly change the test collection name and dimensions. Plain `pytest` ignores `tests/integration/`; enable explicitly:

```bash
# requires reachable Qdrant from .env and a valid CA path
AI_MEMORY_INTEGRATION=1 uv run pytest -q tests/integration
# align with production 1024 dims: AI_MEMORY_INTEGRATION_COLLECTION=ai-memory-v5-test  AI_MEMORY_INTEGRATION_DIMS=1024
```

Related operational switches (defaults in `.env.example`): `AI_MEMORY_RATE_LIMIT*` ingress token bucket; `AI_MEMORY_PURGE*` physical deletion of long-invalidated or expired points; `AI_MEMORY_COLD_SCROLL_PAGES` caps pages per cold-tiering scan; `AI_MEMORY_BRIEF_CACHE_TTL` short-caches `memory_brief`.

## Deployment and rollback

Production uses `<app-dir>/.runtime/venv` (Python 3.14). Example systemd drop-in:

```ini
# /etc/systemd/system/ai-memory-mcp.service.d/runtime314.conf
[Service]
WorkingDirectory=<app-dir>
ExecStart=
ExecStart=<app-dir>/.runtime/venv/bin/python -m app.ai_memory_mcp
```

The runtime must be 3.14: `pyproject.toml` constrains `>=3.14,<3.15` and the code uses `datetime.UTC` from 3.11+. However, code must remain parseable by 3.13 (`[tool.ruff] target-version = "py313"`): hooks are executed by the system 3.13 interpreter, and `ruff format` under py314 rewrites exception catches to the 3.14-only parentheseless PEP 758 form.

### Routine deployment

Production `.env` is usually empty (re-embedding may write back `AI_MEMORY_EMBED_MODEL` / `AI_MEMORY_EMBED_DIMS`); other config is exported from selected profiles in `data/secrets.sqlite`. Deployment does not require running tests; rely on service status, health endpoints and logs. `scripts/deploy-backend.sh` skips tests by default and runs local pytest only with explicit `--with-test`; it backs up only `app`/`cli` by default, and backs up data plus `.env` only with explicit `--with-data-backup`. Both backend and frontend deploy scripts accept an optional `SSH_CONFIG` passed as `-F` to ssh/scp; set `SSH_CONFIG=/dev/null` when the local system ssh_config has broken permissions.

Upload `app/` needed at runtime and `cli/ai-memory.py` for client self-update (and `scripts/` when scripts changed), plus separately stored `.env`, `data/secrets.sqlite` / `data/secrets.key`. The NAS does not install or execute that CLI file. **Do not upload `docs/` or `tests/`**, nor development artifacts like `.pytest_cache/`, `.ruff_cache/`, `__pycache__/`, `*.pyc`, `.venv/`. Manual rsync syncs `app/` and `cli/ai-memory.py`, adding `scripts/` when needed — never copy the whole directory.

1. Record current state: `systemctl is-active ai-memory-mcp`; health check's `embed_cache` and `distill_queue` should show the expected implementations.
2. Back up into a new directory inside the app directory:
   ```bash
   APP=<app-dir>
   BAK="$APP/.deploy-bak-$(date +%Y%m%d%H%M%S)"
   mkdir -p "$BAK"
   cp -a "$APP/.env" "$APP/app" "$APP/data/secrets.sqlite" "$APP/data/secrets.key" "$BAK/"
   [ -f "$APP/cli/ai-memory.py" ] && mkdir -p "$BAK/cli" && cp -a "$APP/cli/ai-memory.py" "$BAK/cli/"
   ```
3. Prepare wheels first if dependencies changed: locally `python -m pip download --no-deps -d <dir> <pkg>==<version>`, copy to production and install with `.runtime/venv/bin/python -m pip install --no-index --find-links <dir> <pkg list>`. Example: document ingestion needs `markdown-it-py`, `mdit-py-plugins`, `mdurl`. Do not run online `uv sync` on an offline production host. The three in-process extensions `ai_memory_retrieval`, `ai_memory_document`, `ai_memory_gm` live inside the venv and do not sync with `app/`; on first deploy or extension changes, rebuild them into `.runtime/venv` on the target host with Python 3.14 using the README's `maturin develop --release` commands.
4. Sync code: `rsync -av app/ <target>:$APP/app/`, and copy `cli/ai-memory.py` to `$APP/cli/ai-memory.py`; add `scripts/` if scripts changed. Verify each written file with `sha256sum`. `scripts/deploy-backend.sh` backs up, uploads, restarts and verifies, with deployment target provided through env vars; add `--with-data-backup` when data, config or migrations are involved.
5. Dry-run migration then apply: `.runtime/venv/bin/python -m app.migrate_secrets --dry-run` should output "secrets already in database"; drop `--dry-run` when `.env` contains new secrets.
6. Seed alternative cache / queue profiles if needed with `python scripts/seed_cache_queue_profiles.py` (idempotent, inserts only non-default rows); preset document directory with `python scripts/seed_doc_parser_profile.py <absolute directory>`.
7. Restart and confirm: `sudo systemctl restart ai-memory-mcp`, `systemctl is-active ai-memory-mcp`, then run `memory_health` and a `/dashboard/` route (401 means auth is active).
8. Rollback: copy `$BAK/app` back over `$APP/app` and restart; if this deploy changed the CLI, also restore the backed-up `cli/ai-memory.py`. If the config database changed, also restore `secrets.sqlite` / `secrets.key`. Script-based rollback points are `app.bak-<timestamp>` / `cli.bak-<timestamp>/ai-memory.py`; a `data.bak-<timestamp>` exists only with `--with-data-backup`. Clients compare version numbers and do not downgrade automatically after a server rollback.

Health check (add `-k` for self-signed certs; add the Bearer if a token is set):

```bash
AUTH=()
[[ -n "${AI_MEMORY_ACCESS_TOKEN:-}" ]] && AUTH=(-H "Authorization: Bearer $AI_MEMORY_ACCESS_TOKEN")
curl -sk -X POST https://<memory-host>:8765/mcp \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  "${AUTH[@]}" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"memory_health","arguments":{}}}'
```

Interpreter rollback: delete the `runtime314.conf` drop-in, `systemctl daemon-reload`, then restart.

## Offline installation

The offline bundle contains Python 3.14, uv and wheels; `./install.sh <target dir>` backs up the old `app/` as `app.bak-*`, leaving `.env` and the old `venv/` untouched. `app.bak-*` contains only `app/`; save `.env` and `data/` separately per step 2 before deploying. The runtime lands in `<target dir>/.runtime/`. Wheels must be cp314 + manylinux with maximum tag no higher than `manylinux_2_34`.

## Data and backups

- Vectors live in Qdrant. `memory_backup` exports each point's payload and the graph's `graph.json`, excluding vectors, `.env` and `data/secrets.sqlite`; to back up vectors too, use Qdrant's own mechanism. Separately save `.env`, `app/` and `data/` per routine deployment step 2. Legacy `data/history.db` can be deleted; the service no longer reads or writes it.
- Use `memory_export` before switching collection or model. Only relative filenames under `data/exports/` are allowed; absolute paths and `..` are rejected; both gzipped and expanded sizes must stay ≤ 32 MiB. `memory_import` recomputes embeddings in batches of 32 first, then upserts under the write lock; returns busy if the lock is held.
- Object storage supports one primary target plus optional independent secondary replicas: the selected profile is the only primary, and other profiles marked "secondary" are replicas whose count is adjusted on the Object Storage page. Every artifact is uploaded to all targets, listed as a union, downloaded with primary-to-replica fallback, and pruned to 5 copies on each target; any configured target failure fails the backup while keeping the local copy.
- The unified 04:00 run backs up memory payloads, a compressed Qdrant snapshot, SQLite state/configuration, and the latest Graphiti dump. Each kind can be switched on the page, and `AI_MEMORY_BACKUP_KEEP` defaults to 5 local and remote copies. See the Chinese operations document for the full artifact, restore, and migration-gate details. Every memory call leaves `ai-memory-<timestamp>.tar.gz` in `AI_MEMORY_BACKUP_DIR` (default `data/backups`). `AI_MEMORY_BACKUP_TARGET` can upload to FTP, S3-compatible OSS or WebDAV; `oss` equals `s3`, `webdev` equals `webdav`; leaving it empty keeps local only. Remote targets require `AI_MEMORY_BACKUP_KEY`: uploaded content is AES-GCM ciphertext, and an empty key permits local plaintext only; a wrong key fails restore.
- `AI_MEMORY_BACKUP_TLS` defaults to `true`: S3 and WebDAV use `https`, FTP uses explicit TLS. Archives larger than `AI_MEMORY_BACKUP_CHUNK_BYTES` (default 8 MiB) upload in chunks: S3 multipart, FTP `REST` resume, WebDAV `Content-Range`; progress is in `{name}.upload.json` with the archive `sha256`. Archive cap 32 MiB, per-member expanded cap 64 MiB, and only `memories.json`, `history.db`, `graph.json` are read. Backups serialize on `BACKUP_LOCK`; scrolling Qdrant takes no write lock.
- `memory_restore` rolls back from an archive: memories recompute vectors from bodies, graph nodes and edges replay from `graph.json`; if no local archive exists, chunks download from remote and `.partial` resumes next time; omitting the name uses the latest. Points with identical bodies are untouched; missing and changed ones are written back.
- S3 uses SigV4 with path-style by default: set `AI_MEMORY_S3_ENDPOINT`, `AI_MEMORY_S3_BUCKET`, `AI_MEMORY_S3_ACCESS_KEY`, `AI_MEMORY_S3_SECRET_KEY`, region defaults to `us-east-1`. FTP uses `AI_MEMORY_FTP_HOST`, `AI_MEMORY_FTP_USER`, `AI_MEMORY_FTP_PASSWORD`, `AI_MEMORY_FTP_DIR`, passive mode on port 21 by default; FTPS always verifies the server certificate and hostname, and a private CA can be set with `AI_MEMORY_BACKUP_CA_FILE`. WebDAV uses `AI_MEMORY_WEBDAV_URL`, `AI_MEMORY_WEBDAV_USER`, `AI_MEMORY_WEBDAV_PASSWORD`, issuing MKCOL on the directory before upload.
- With `AI_MEMORY_BACKUP_INTERVAL > 0` backups repeat every N seconds in the background; `0` runs only on manual backup calls. `AI_MEMORY_BACKUP_AT=04:00` is the default daily local time and takes precedence over the interval. If 24 hours have passed since the last success and CPU / memory are below `AI_MEMORY_BACKUP_MAX_CPU` / `AI_MEMORY_BACKUP_MAX_MEM` (default 50% each), an early catch-up run triggers; at 48 hours it backs up immediately regardless of load. Only success updates `last_ok` in `data/backup-state.json`; upload failure keeps the local archive and retries in 15 minutes.
- Only `AI_MEMORY_VECTOR_STORE=qdrant` is supported; core memory version rollback also relies on Qdrant.

### Graphiti graph backup

Qdrant bodies remain the source of truth. `memory_backup` does not replace a graph copy. Live Graphiti is `bolt://10.147.17.150:7688`, data directory `/opt/neo4j-graphiti/data`. Community `neo4j-admin database dump` cannot dump a mounted database, so [`scripts/backup-graphiti.sh`](../../scripts/backup-graphiti.sh) copies the data directory. A hot copy keeps an active transaction log, so the script starts that copy on Bolt `27688`, shuts it down cleanly, then checks and dumps it. Backup and drill do not stop `neo4j-graphiti.service`; live `7688` stays reachable.

```bash
# Run as root on the graph host. The script itself does not install the timer and does not delete the 2026-12-06 / 12-13 tarballs.
./scripts/backup-graphiti.sh backup
./scripts/backup-graphiti.sh latest
NEO4J_PASSWORD=... ./scripts/backup-graphiti.sh drill
```

Archives land in `/opt/graphiti-backups/<timestamp>/neo4j.dump`, keeping 5 copies and an 8 GiB directory cap by default. The 04:00 job pulls the newest dump and MANIFEST over read-only SSH, seals them as a streaming artifact, keeps the newest 5 encrypted copies locally under `data/backups/graphiti/`, and uploads them to the default object storage. Because the object storage and Graphiti run on the same host, the local copy on the runtime host is the cross-host fallback if that host is lost; losing both hosts leaves no copy. `backup-graphiti.sh restore` prepares an isolated `/opt/neo4j-graphiti-restore` instance and never overwrites the live home. A drill loads the dump into `/opt/neo4j-graphiti-drill` on Bolt `17688` / HTTP `17475`, copies the live `system` store so the same account can read node and relationship counts, then stops the drill instance. Do not restore any old tarball or new dump onto the live `/opt/neo4j-graphiti`. On the graph host the script is `/opt/backup-graphiti.sh`. `graphiti-backup.timer` runs `/opt/backup-graphiti.sh backup` every day at 03:20; the unit files are `scripts/graphiti-backup.service` and `scripts/graphiti-backup.timer`. The 2026-12-26 current-store archive is `/opt/graphiti-backups/20261226-110443/neo4j.dump` (157149700 bytes); the same-day drill read 6710 nodes and 12669 relationships, matching the live counts. The 12-06 and 12-13 tarballs and the 12-24 dump stay in place.

## Metrics and alerts

`GET /metrics` returns Prometheus text (`text/plain; version=0.0.4`). Auth matches `/dashboard`: when `AI_MEMORY_ACCESS_TOKEN` is set, send `Authorization: Bearer`. Counters are in-process and reset to 0 on restart.

| Series | Meaning |
|---|---|
| `ai_memory_search_duration_seconds` | `memory_search` latency histogram (seconds) |
| `ai_memory_search_requests_total{result}` | `ok` / `abstain` (`no_relevant_match`) / `error` |
| `ai_memory_queue_depth{queue}` | `distill`, `review` (pending), `graphiti`; omitted if a queue cannot be read |
| `ai_memory_backup_failures_total` | number of failed backups in this process (no successful backup) |
| `ai_memory_graph_circuit_open{graph}` | 1 when the consecutive-failure window is open for `graphiti` or retired `projection` |
| `ai_memory_llm_requests_total{task,outcome}` | background primary-model calls, `outcome` = `ok` / `empty` / `error` / `timeout` |
| `ai_memory_llm_duration_seconds_sum/count{task}` | background primary-model call latency |
| `ai_memory_llm_tokens_total{task,kind}` | token counts when model usage is returned (`prompt` / `completion` / `total`) |
| `ai_memory_llm_fallbacks_total{task,reason}` | background fallback events (e.g. small model → primary model) |
| `ai_memory_eval_regressions_total{eval}` | regressions detected by the evaluation guard |

Graphiti HTTP calls (graph page, entity maintenance) short-circuit with `graph_circuit_open` for 30 s after 3 consecutive connection failures or 5xx, without issuing further requests. Failures on the retrieval path only set the same metric to 1; calls are still attempted. The retired projection store skips calls inside its window anyway. 401 and query errors do not count as failures.

Alerts are edited in the single alert row under "System settings → App config" and take effect immediately on save. An empty URL stops sending. Payload is JSON with `type` = `alert` and no memory bodies. When the signing secret is non-empty, `X-AI-Memory-Signature: sha256=<HMAC-SHA256>` is attached. A single background worker has a 5 s timeout and up to 3 retries on 5xx / 408 / 429. The same alert name does not repeat within 900 s by default. Empty thresholds use defaults: slow search 5000 ms, abstain sample 20, abstain ratio 0.5, queue depth 100, cooldown 900 s. In-process variables: `AI_MEMORY_ALERT_WEBHOOK_URL`, `AI_MEMORY_ALERT_WEBHOOK_SECRET`, `AI_MEMORY_ALERT_SEARCH_MS`, `AI_MEMORY_ALERT_ABSTAIN_MIN`, `AI_MEMORY_ALERT_ABSTAIN_RATIO`, `AI_MEMORY_ALERT_QUEUE_DEPTH`, `AI_MEMORY_ALERT_COOLDOWN_S`. Evaluation guard thresholds in-process: `AI_MEMORY_EVAL_GUARD_SCORE_DROP` (default 0.05), `AI_MEMORY_EVAL_GUARD_LATENCY_RATIO` (default 1.5), `AI_MEMORY_EVAL_GUARD_LATENCY_DELTA_MS` (default 100), `AI_MEMORY_EVAL_GUARD_ABSTAIN_DELTA` (default 0.10); comparable baselines can be placed in `data/eval-guard/baselines.json` keyed by `eval_recall` / `eval_answer` / `rewrite_eval` / `brief_eval`, with the previous report preferred when available; recall, answer-level and query rewrite first compare `query_rewrite`, `query_rewrite_mode`, `onnx_rerank`, `rerank_provider` in both reports `meta`, and if either side is missing or differs, record `compared=false` / `skip_reason=config_missing|config_mismatch` (`compatible=false`) and skip alerting, writing the result into the memory inspection report's `eval_guard`.

| Alert | Default condition |
|---|---|
| `search_slow` | a single search ≥ `AI_MEMORY_ALERT_SEARCH_MS` (5000) |
| `abstain_rate` | among the last up to 50 successful searches, abstain ratio ≥ `AI_MEMORY_ALERT_ABSTAIN_RATIO` (0.5) with samples ≥ `AI_MEMORY_ALERT_ABSTAIN_MIN` (20) |
| `queue_backlog` | any queue depth ≥ `AI_MEMORY_ALERT_QUEUE_DEPTH` (100) |
| `backup_failure` | a backup had no success |
| `graph_circuit` | circuit breaker transitioned from closed to open |
| `eval_regression` | recall, answer-level, query rewrite or brief compression score dropped, or latency / abstain false-return exceeded thresholds vs previous report / baseline |

Local Prometheus runs in Docker, with time-series data under the current user's `doc/prometheus` (do not put it in the repo):

```bash
mkdir -p "$HOME/doc/prometheus"
# in prometheus.yml scrape http://host.docker.internal:8765/metrics
# if a token is set, write the bearer to $HOME/doc/prometheus/token (mode 600), never commit it
docker run -d --name ai-memory-prometheus \
  --add-host=host.docker.internal:host-gateway \
  -p 127.0.0.1:9090:9090 \
  -v "$HOME/doc/prometheus:/etc/prometheus:ro" \
  -v "$HOME/doc/prometheus/data:/prometheus" \
  prom/prometheus:v2.55.1 \
  --config.file=/etc/prometheus/prometheus.yml \
  --storage.tsdb.path=/prometheus
```

When config file and token live in the mounted directory, put `prometheus.yml` at the directory root and data in `data/`. The container process runs as uid 65534, so give it write access to the data directory: `sudo chown -R 65534:65534 "$HOME/doc/prometheus/data"`. UI at `http://127.0.0.1:9090`.

## Branches and releases

Features are committed on `dev` and pushed to `origin/dev`. `master` accepts only commits ready to release. Release tags go only on `master`, never on `dev`. These scripts do not deploy or restart services.

Release:

1. `dev` worktree clean and pushed to `origin/dev`.
2. `git checkout master && git merge --ff-only dev`. If fast-forward is impossible, stop, inspect the divergence, and never force-push.
3. `python scripts/release.py prepare patch` (or `minor` / `major`). It bumps the version in `pyproject.toml`, writes commits since the last `v*` tag into `CHANGELOG.md`, and commits locally as `chore: 发布 vX.Y.Z`.
4. `GITEE_TOKEN=... python scripts/release.py publish`. It creates an annotated tag, pushes `origin master` and the tag, then creates a Gitee Release. The token is read only from the environment, never written into the repo.

Hotfixes on `master`: commit and release a patch as above, then `git checkout dev && git merge --ff-only master` to bring the release commit back to `dev`. If `publish` fails at Release creation, the tag may already be remote; supply the token and run `python scripts/release.py publish --release-only`. `changelog` and `prepare --dry-run` only print, changing no files.

## Security

- Logs record tool name, status, count and latency, never memory bodies or secrets.
- Non-loopback listening requires `AI_MEMORY_ACCESS_TOKEN` or startup is refused; verification uses `hmac.compare_digest`, auth runs outside the body-size limit so unauthorized requests get 401 first.
- IP allow/deny lists are in "System settings → App config", on the same row as Host and Origin allowlists. Saving takes effect immediately, and invalid addresses or CIDRs are rejected. Denylist wins. Only the TCP peer address is inspected; for reverse proxies enforce source restrictions at the proxy. When the allowlist is non-empty, local loopback (`127.0.0.1`, `::1`) is still permitted so you can fix the list on this machine; putting loopback in the denylist blocks local access. In-process: `AI_MEMORY_IP_ALLOWLIST` / `AI_MEMORY_IP_DENYLIST`.
- Audit forwarding is on the same page under "Audit forwarding". An empty URL stops sending. Payload matches local JSONL without bodies; when the signing secret is non-empty, `X-AI-Memory-Signature: sha256=<HMAC-SHA256>` is attached. A single background worker with a bounded queue (256), 5 s timeout and up to 3 tries on 5xx / 408 / 429; other 4xx are not retried. `AI_MEMORY_ACTIVITY=false` disables only the local JSONL; webhooks still send. In-process: `AI_MEMORY_AUDIT_WEBHOOK_URL` / `AI_MEMORY_AUDIT_WEBHOOK_SECRET`. Reverse-proxy Basic Auth and TLS are in [docker.md](../guides/docker.md).
- When changing the access token, the old token stays valid for "Old token grace hours" (default 24, 1–168), with the deadline shown on the same row and written at save time. In-process: `AI_MEMORY_PREVIOUS_TOKEN` / `AI_MEMORY_PREVIOUS_TOKEN_UNTIL`.
- MCP Host / Origin allowlists: without `AI_MEMORY_ALLOWED_HOSTS`, only `HOST`, `HOST:PORT` and the local hostname are allowed, not external mapped addresses; configure `AI_MEMORY_ALLOWED_HOSTS` explicitly for public entry points. Without `AI_MEMORY_ALLOWED_ORIGINS`, `http://…` and `https://…` are generated from hosts.
- Request body cap defaults to 64 KiB, over-limit returns 413; forged `Content-Length` is also blocked.
- `AI_MEMORY_ACCESS_TOKEN` in the environment remains this instance's admin token with read, write and delete access. Scoped tokens can also be issued as read-only or writable over all, one project, or global only, with optional expiry. Rotation issues a new token while the old one stays valid during the grace period (default 24 h, `grace_hours` 1–168); revocation is immediate. Plaintext appears only once in create/rotate responses, and only hashes are stored in the database. This is not multi-tenancy. Project tokens cannot read global, nor back up, change config or issue tokens. `/metrics` and `/activity/api` are restricted to admin and `all`-scope tokens; the client nodes page and `/dashboard/client-nodes` are admin-only and reject even `all`-scope scoped tokens.
- Never write secrets, tokens, passwords or private keys into memories: `user:pass@host` in URLs, JWTs starting with `eyJ`, and values immediately following separators after 密码 / 口令 / 密钥 / 秘钥 / 私钥 are rejected.
- `memory_export` / `memory_import` accept only relative filenames under `data/exports/`; archives and exports have gzip size caps to avoid compression bombs.
- CI's Semgrep step reads `.semgrep/rules.yml` in the repo to statically check `file://` / non-http(s) `urlopen` (SSRF), dynamically concatenated SQL and weak hashes; it is a gate only and does not alter runtime behavior. Existing legitimate exceptions carry a preceding `# nosemgrep` annotation with a reason (weak-hash rules use `# nosemgrep: ai-memory-weak-hash`); new calls should explicitly validate scheme or use parameterized queries.

## AstrLink Guard privacy detection service

A separate HTTP service running the AstrLink Guard INT8 model for sensitive information detection / redaction, pure CPU local inference. Independent of `ai-memory-mcp`, with its own port, token and venv.

| Item | Description |
|---|---|
| Service | `astrlink-guard.service` (systemd, `Restart=always`, `enabled`) |
| Directory | `<app-dir>/astrlink-guard/` |
| Code | `guard_service.py`; venv in `.venv/` (Python 3.14, onnxruntime, tokenizers, numpy) |
| Model | `model-int8/` (QuantumNous/astrlink-guard v0.1.3, INT8, ~36 MiB external data + 324 KiB graph) |
| Listening | default `127.0.0.1:8390`, overridden by `GUARD_HOST` / `GUARD_PORT`; internal network only |
| Auth | `GUARD_ACCESS_TOKEN` in `.env` (chmod 600), `Authorization: Bearer`; `/health` requires no auth |
| Logs | `guard.log` in the same directory (stdout/stderr append) |

JSON endpoints:

- `GET /health`: returns model name, default threshold and label list.
- `POST /v1/detect`: `{"text":"…","min_score":0.8}` → `{"spans":[{"label","text","start","end","score"}],"count","elapsed_ms"}`, where `start`/`end` are Unicode character offsets.
- `POST /v1/redact`: same input → `{"text":"redacted text","map":{"‹EMAIL_1›":"original"},"spans":[…]}`, placeholders like `‹PERSON_1›`, `‹SECRET_1›`.
- `POST /v1/restore`: `{"text":"redacted text","map":{…}}` → `{"text":"restored text"}`.

```bash
BASE=http://<guard-host>:8390
TOKEN=<GUARD_ACCESS_TOKEN>
curl -sS "$BASE/health"
curl -sS -X POST "$BASE/v1/detect" \
  -H "Content-Type: application/json" -H "Authorization: Bearer $TOKEN" \
  -d '{"text":"请联系示例用户，邮箱 user@example.com"}'
```

Inference follows the official quick start: 512-token window, 128-token overlap, BIO decoding + offset consistency, default minimum score 0.8, with cross-window dedupe and merge on long text. Ten entity types: `private_person`, `private_address`, `email`, `phone`, `account`, `payment_card`, `ip_address`, `url`, `common_secret`, `private_date`. Raising `min_score` reduces false positives; below 0.8 false positives increase noticeably.

- **Startup warmup**: before listening, runs full inference on three synthetic samples (short Chinese, English containing a secret, long text triggering sliding window), ~1 s, reducing first-request latency from ~230 ms to 6–10 ms. Warmup failure logs a warning only and does not block startup; `GET /health`'s `warmed` / `warmup_ms` confirms it. Disable with `GUARD_WARMUP=false` (not recommended).
- **CPU threads**: `GUARD_INTRA_THREADS` (default 2), `GUARD_INTER_THREADS` (default 1), plus `session.intra_op.allow_spinning=0`. ONNX sessions use `ORT_ENABLE_ALL`, and inference is serialized by an in-process lock.
- **Request limits**: `GUARD_MAX_BODY` (default 2 MiB), `GUARD_MAX_TEXT` (default 100000 chars); long text uses a 128-token overlap sliding window.

```bash
sudo systemctl status astrlink-guard
sudo systemctl restart astrlink-guard
tail -f <app-dir>/astrlink-guard/guard.log
```

Model files come from `QuantumNous/astrlink-guard` (`int8/`); verify `CHECKSUMS.json` when downloading. Dependencies are installed in the service's own venv — do not use system Python.
