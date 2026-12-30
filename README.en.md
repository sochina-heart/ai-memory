# Shared Memory Service

A self-hosted long-term memory service for coding agents. Raw text and vectors live in your own
Qdrant; fact extraction, reflection and summarization go through OpenAI-compatible endpoints.
It is built for a single instance, a small number of projects and long-running operation — not a
multi-tenant SaaS.

## Core capabilities

- **Write text as-is, then enrich in the background**: `memory_add` saves raw text verbatim,
  without LLM rewriting; facts, core slots and entity relations are extracted afterwards. Paths
  and commands are never handed to the model.
- **Machine-independent scopes**: pass a git remote, an SVN URL, or a stable slug as `project`, so the same
  memory is used across machines and operating systems. Old path-based scopes can be migrated with
  `memory_migrate_project`.
- **Hybrid retrieval**: dense + BM25 in the in-process extension `ai_memory_retrieval` + an optional Graphiti entity channel, with
  weighted RRF for fusion and MMR for near-duplicate removal; low scores reject the whole page
  (`no_relevant_match`), and retrieval gaps are recorded in `GET /dashboard/search-gaps`.
- **Three core slots**: each scope has a `who` / `where` / `task` block (2000 characters total by
  default) included in every `memory_brief`; replacements keep the old version, which can be
  rolled back with `memory_core_restore`.
- **Time and versions**: `valid_from` / `invalid_at` / `as_of`, `expiration_date` and `supersedes`;
  `memory_get` shows expired and superseded entries, and `memory_history` expands the version chain.
- **Decay and cold storage**: hits adjust ranking weight; unused non-core memories are marked
  `cold` (skipped by default retrieval, re-heated on a hit) rather than physically deleted.
- **Credential redaction**: regex + a local ONNX model replace secrets with `[REDACTED:<kind>]`;
  the client keeps the real value location in `secret_ref`, and missing pointers are marked
  explicitly. The redaction level can only be set on the server.
- **Optional local small model**: add a local model profile in settings (`provider=onnx` decodes
  100-200 MB int8 ONNX causal models in-process, or `provider=openai` points at a local
  OpenAI-compatible server). Background tasks opt in by task name and ratio with fallback to the
  primary model; disabled by default and the embedding model is never replaced.
- **Review and continuous consolidation**: `staging` stays out of retrieval by default; the review
  page can accept or reject entries, and pending items are archived after a timeout. The merge
  candidates page handles stock near-duplicates and offers AI pre-review: the current chat model
  suggests merge / dismiss / manual review with a reason per pair (also available on a
  configurable schedule), and nothing is merged until a person confirms. Background distill / evolve / end-of-day summary / core backfill compute
  embeddings outside the write lock and project to the graph store outside it too.
- **Operations and backups**: the dashboard manages runtime switches, config profiles, the review
  queue, retrieval gaps, graph views, activity trends, backups and scheduled tasks (including
  independent schedules and manual runs for service health checks, negative
  feedback regression, and stock near-duplicate scans; tasks are staggered by priority and the
  stagger step is configurable on the page and applied live); daily local
  archives, with optional FTP / S3 / WebDAV. `memory_export` / `memory_import` move between
  collections or models.
- **Recall eval**: runs from the schedules page on an interval; `recall@5` / `top1` are a
  regression ruler, not an absolute score. Every generation and scoring pass archives its
  question file and report under `data/`; execution logs are in the task's "execution records"
  and the results are available from `/dashboard/eval-recall`. Questions are reverse-generated
  from stored memories and never enter the repo.
- **Evaluation and background observability**: the smart diagnostics section has 15 pages —
  answer eval, diagnosis detail, gap clustering, gap questions, conflict suggestions, cross-scope
  migration, AI decision digest, tag suggestions, fact audit, tuning suggestions, injection marks,
  rerank eval, injection eval, rewrite eval and brief compression. Scheduled-task results can
  also go through LLM triage review, per-category auto-apply and a unified AI decision digest
  (default-off in code, enabled on NAS production, auditable and reversible). Recall, answer, rewrite and brief-compression
  runs are compared against the previous report or a saved baseline; regressions are written to
  the health report and sent through the existing alert webhook. Background LLM calls record
  outcome, latency, reported tokens and fallbacks per task.

See [docs/guides/usage.en.md](docs/guides/usage.en.md) for the full tool list and field conventions.

## Architecture

```text
Codex / Claude Code / other MCP clients
        │
        ├── MCP  /mcp  ──┐
        └── CLI  ai-memory  ──┤
                         ▼
                 Shared memory service (Granian, single worker)
                         │
        ┌────────────────┼─────────────────┐
        ▼                ▼                 ▼
     Qdrant          OpenAI-compatible     Graphiti (optional)
   text/vectors      embed / LLM            entities
        │
 Garnet / NATS / SQLite (optional cache and async queues)
```

The client CLI turns one call into a `tools/call`, avoiding the cost of loading every tool schema
in each session. See [docs/guides/cli.md](docs/guides/cli.md).

## Quick start

You need Python 3.14, `uv`, a Qdrant instance, and OpenAI-compatible LLM and embedding endpoints.
Using the default redaction mode `both` / `model` / `reject` also requires a local AstrLink Guard
int8 model directory (`model_int8.onnx`, `tokenizer.json`, `labels.json`). Toolchain versions are
pinned in `.mise.toml` (Python 3.14.10 / uv 0.10.6 / Node 26.15.0 / npm 11.21.3 / Rust 1.100.1);
run `mise install` to match. Optional local ONNX rerank, injection, and fact-audit NLI models are documented in
[docs/operations/operations.en.md](docs/operations/operations.en.md). Tokenization and BM25
live in `ai_memory_retrieval`. Document packing lives in `ai_memory_document`. Legacy SM3 / SM4
lives in `ai_memory_gm`. The container image builds all three. On bare metal, install a Rust
toolchain and build them into the virtual environment; otherwise importing `app.retrieval`,
`app.document_parser`, or `app.gm_cipher` fails.

**Containers** (ships with a local Qdrant; set `AI_MEMORY_ACCESS_TOKEN` and `QDRANT_API_KEY` in `.env`, then fill in the rest of config in the UI —
see [docs/guides/docker.md](docs/guides/docker.md)):

```bash
docker compose up -d --build
```

**Bare metal**:

```bash
git clone <your-fork-url> ai-memory && cd ai-memory
uv sync --frozen
uv pip install 'maturin>=1.8,<2'
.venv/bin/maturin develop --release --manifest-path native/ai_memory_retrieval/Cargo.toml
.venv/bin/maturin develop --release --manifest-path native/ai_memory_document/Cargo.toml
.venv/bin/maturin develop --release --manifest-path native/ai_memory_gm/Cargo.toml
cp .env.example .env    # at minimum set LLM, embedding and Qdrant; see .env.example for all variables
uv run ai-memory-mcp         # listens on 127.0.0.1:8765, MCP endpoint /mcp
```

Secrets may stay in `.env`, or you can check with
`uv run python -m app.migrate_secrets --dry-run` and then drop `--dry-run` to migrate them into
`data/secrets.sqlite`; after migration `.env` keeps only non-sensitive settings.

For access from outside the host you must set `AI_MEMORY_ACCESS_TOKEN` and configure TLS; do not
disable `AI_MEMORY_REQUIRE_AUTH_NON_LOOPBACK`. `memory_health` reports the model, cache, queue,
backup and graph-store settings; failed calls leave a short code in the log.

Client setup (the CLI is the quickest; launchers, hooks and per-client configuration for
Windows / Linux are in [docs/guides/cli.md](docs/guides/cli.md) and
[docs/guides/client-integration.md](docs/guides/client-integration.md)):

```bash
python cli/ai-memory.py health
python cli/ai-memory.py brief
python cli/ai-memory.py add "Project decided to use git remote for scope" --project github.com/org/repo
```

With a CA file the CLI uses strict chain verification (including SAN hostname checks) and can
also check `pin_sha256` as a second layer. Without a CA file the CLI requires the leaf-certificate
`pin_sha256` (or `AI_MEMORY_PIN`); an empty pin refuses the connection.

Clients that mount MCP directly should point at `/mcp` with `Authorization: Bearer <token>`;
restart the client completely after any tool-signature change.

## Daily usage conventions

```text
memory_brief (session start)
  → do the work; call memory_search when context is missing
  → reusable preference / decision / command / gotcha from the user → memory_add
  → only when a task fails or results are unexpected → memory_reflect at the end
```

Do not `reflect` on successful paths, and do not `add` and `reflect` the same sentence. When the
text contains credentials, always pass `secret_ref` too. Pass a git remote, SVN URL, or slug for project
memories; leave `project` unset for global preferences.

## Web dashboard

The browser reads and writes through the same-origin `/activity` and `/dashboard` APIs, never
through `/mcp`. It is React 19 + TypeScript + Vite, and the built assets are served by the backend
on the same port `8765` at `/`. Without `web/dist`, MCP and the APIs still work — only the pages
are missing.

Navigation has ten entries in four groups and three layouts: **left** (grouped sidebar), **top**
(module bar; hover or click a module to open its pages in a vertical menu), and **left + top**
(top modules plus the current group's pages in the sidebar). Switch layouts from the control in the
sidebar footer or the top bar; the choice is stored in `localStorage`. Narrow screens always use a
drawer.

- **Operations**: overview, request records (filter by date / tool / result, paginated failure details).
- **Memory and retrieval**: memory management (list / three core slots / memory health), review
  (pending queue / merge candidates with AI pre-review / archived / skill drafts with confirm and publish), retrieval and
  graph (smart search / knowledge graph / evolution timeline), smart diagnostics (answer eval /
  diagnosis detail / gap clustering / gap questions / conflict review / cross-scope migration /
  AI decision digest / tag suggestions / fact audit / tuning suggestions / injection marks /
  rerank eval / injection eval / rewrite eval / brief compression).
- **History and maintenance**: data maintenance (backup and restore / project migration and purge / retention).
- **Service configuration**: models and storage (models, vectors, Graphiti, object storage, cache,
  queues), document parsing (config / records), system settings (encryption, dictionaries,
  scheduled tasks, app config, config prefix map).

Use the **Sign in** button at the bottom of the sidebar (top-right in the top layout) with
`AI_MEMORY_ACCESS_TOKEN`. The token is stored only in `sessionStorage`, never in a URL or in `.env`.
Private memories are not listed by default, and write operations such as delete and migrate require
confirmation. Request records only start from new calls made after activity logging is enabled; old
logs are not backfilled.

List rows are single-line with an ellipsis and a **View** action that opens the full record;
timestamps use `YYYY-MM-DD HH:mm`. Navigation offers 7 themes (Aurora / default, Apple, Ocean,
Emerald, Eyecare, GitHub Light, Neon) via a picker in the nav bar (top-right in top layout, bottom
of the sidebar in sidebar layout); each theme drives semantic CSS variables (`html[data-theme]`)
for surface, text, accent, status, chrome, radii and shadows, and the choice is persisted in
`localStorage` as `ai-memory.theme`. Buttons, inputs, selects and filter bars follow a consistent
sizing rhythm, with dark surfaces and high-contrast focus states in the Neon theme. UI copy stays trimmed: field explanations and optional hints live in input placeholders, merged tab pages share one tab-strip and content spacing, the backup/restore cards are compact with the last successful backup inline in the backup card, and the entity alias/merge panel on the knowledge graph page is collapsed by default. Tags, badges, buttons, disabled states and secondary text all follow theme semantic variables, so no hardcoded light patches appear in dark mode. The theme catalog is `web/themes/index.json`, and each theme is a `web/themes/<id>.css` file declaring CSS variables under `html[data-theme='<id>']`; copy a theme file, change its id and add a manifest entry as described in [web/themes/README.md](web/themes/README.md) to add a custom theme without rebuilding.

For development (first run the service on local port `8765`; Vite proxies `/activity` and
`/dashboard` to `VITE_API_PROXY`, default `http://127.0.0.1:8765`):

```bash
cd web
cp .env.example .env
npm ci && npm run dev      # also lint / build / preview
```

The server allows `http://localhost:5173` and `http://127.0.0.1:5173` by default. A production
build with `cd web && npm run build` writes `web/dist` (leave `VITE_API_BASE` empty for same-origin);
container builds do this automatically. For a standalone domain connecting directly, set
`VITE_API_BASE` to the service origin and rebuild, add the page origin to
`AI_MEMORY_ACTIVITY_ORIGINS`, and make sure the HTTPS certificate is trusted by the browser.
To point the local dev page at a remote backend, set `VITE_API_PROXY` to its HTTPS origin
(e.g. `VITE_API_PROXY=https://host:8443 npm run dev`).

## Deployment

The systemd unit, TLS, certificates, cache and queue backends, backups, migration and
troubleshooting are in [docs/operations/operations.en.md](docs/operations/operations.en.md).
Releases use `scripts/release.py` and are tagged from `master` only. Publish the frontend
separately with `scripts/deploy-frontend.sh`; `DEPLOY_HOST`, `DEPLOY_PORT` and `WEB_ROOT`
override its defaults, and `SSH_CONFIG=/dev/null` bypasses a broken system ssh_config.

In production Garnet is the default embedding cache, NATS the async consolidation queue, and
Graphiti a separate graph store. When these are absent, the cache and queue fall back to
in-process memory and graph features are disabled; Qdrant reads and writes continue normally.
Back up `app/`, `data/` and the config before deploying; sync only code and config — do not upload
`docs/`, `tests/` or the virtual environment. Build `ai_memory_retrieval`, `ai_memory_document`,
and `ai_memory_gm` again on the target machine with its own Python 3.14. The extensions live in
the virtual environment and do not travel with `app/`. Copying only `app/` still requires
`defusedxml` in that environment (`uv sync --frozen` installs it); backups use it to parse remote
XML. Qdrant hostname verification stays on by default. Setting
`AI_MEMORY_QDRANT_TLS_VERIFY_HOSTNAME=false` accepts another name from the same CA and logs a
warning at startup.

## Development

```bash
uv sync --frozen --group dev
uv pip install 'maturin>=1.8,<2'
.venv/bin/maturin develop --release --manifest-path native/ai_memory_retrieval/Cargo.toml
.venv/bin/maturin develop --release --manifest-path native/ai_memory_document/Cargo.toml
.venv/bin/maturin develop --release --manifest-path native/ai_memory_gm/Cargo.toml
uv run ruff check && uv run ruff format --check
uvx semgrep scan --config .semgrep/rules.yml --error --metrics=off app cli scripts guard_service.py
uv run pytest
```

Integration tests are skipped by default; set `AI_MEMORY_INTEGRATION=1` to run them against a
dedicated collection. Retrieval evaluation has two tracks: `tests/eval_set.py` is a fixed small
corpus for CI regression, while `scripts/eval-recall.py` runs a hand-made set against the live data.
**The questions are reverse-generated from memory text, so the numbers are inflated — use them only
for before/after comparison, not as an external quality score.** Records are in
[docs/testing/eval-history.md](docs/testing/eval-history.md).

Code must stay valid Python 3 syntax: write `except (A, B):`, never the 3.14-only unparenthesized
PEP 758 form. `[tool.ruff] target-version` is pinned to `py313`; otherwise `ruff format` strips the
parentheses back, and hooks run under a 3.13 interpreter would fail with a SyntaxError.

## Scope and trade-offs

- No multi-tenancy or owner isolation: one token, with global, project, and an optional shared group scope bound to a project.
- No management of client context windows (sliding and eviction are left to the client); no
  session-memory layer.
- No end-to-end encryption; remote backups can be encrypted with AES-GCM.
- The graph is an optional additional layer; Qdrant remains the source of truth for raw text.
- No publicly comparable benchmark (see [docs/design/open-questions.md](docs/design/open-questions.md));
  explicit non-goals and deferred items are in [docs/plans/remaining.md](docs/plans/remaining.md).

## Documentation

- [Tools, scopes, writes and retrieval](docs/guides/usage.en.md) ([中文版](docs/guides/usage.md))
- [Client CLI and hooks](docs/guides/cli.md)
- [Windows client setup](docs/guides/client-integration-windows.md) / [Linux client setup](docs/guides/client-integration-linux.md)
- [Running in containers](docs/guides/docker.md)
- [Deployment and operations](docs/operations/operations.en.md) ([中文版](docs/operations/operations.md))
- [Comparison of common memory approaches](docs/design/memory-approaches.md)
- [Evaluation records](docs/testing/eval-history.md)
- [Test workflow and data cleanup](docs/testing/tests.md)
- [Performance measurements](docs/design/performance.md)
- [Design trade-offs and open questions](docs/design/open-questions.md)
- [Computations that can move into an extension](docs/design/native-extensions.md)

## License

MIT, see [LICENSE](LICENSE).
