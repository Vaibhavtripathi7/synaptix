# Synaptix

A study and research workbench. Upload lecture notes, slides and papers, ask questions across
them, and get answers that cite the page they came from. Scanned and handwritten pages are
transcribed to Markdown and LaTeX by a vision model and indexed like everything else. Clicking a
citation opens the page it came from, and on a typed page highlights the exact block. Study guides
cover every chunk of a document, comparisons retrieve the same facets from both papers, and every
point in either links back to the passages it rests on.

Live at <https://synaptix-vaibhav.indiasouthcentral.cloudapp.azure.com> (the app is at `/app/`),
on one small VM since December 2026. Visitors bring their own free Gemini key, or use an invite
link with a few free questions. Stage-by-stage timings, on a laptop and on the server, are in
[`bench/latency.md`](bench/latency.md).

![A question about a paper is answered from the cache, its citation opens the highlighted passage, then a new question streams in about 6 seconds](docs/demo.gif)

*Recorded on the live site: a suggested question comes back from the cache, a citation opens its
page with the passage highlighted, and a new question streams with its stage timings.*

## Architecture

![Architecture: the browser talks to FastAPI through Caddy; FastAPI uses Postgres with pgvector, a queue Redis, a cache Redis and blob storage, and calls Gemini; an arq worker ingests documents; Prometheus and Grafana watch both](docs/architecture.png)

| Layer | Choice | Why |
|---|---|---|
| API | FastAPI, async SQLAlchemy 2.0 | streaming answers, typed schemas, one DB session per request |
| Jobs | arq on Redis | async, small, timeouts built in |
| Store | Postgres 17 + pgvector (HNSW) + tsvector (GIN) | vectors, full-text search, metadata and transactions in one place |
| Parse | PyMuPDF + `pymupdf-layout` | typed blocks (heading, text, table, figure) with bboxes, tables as Markdown |
| LLM | Gemini via `google-genai` (Vertex or API key) | vision for figures and OCR, structured JSON output, streaming |
| Embed | `gemini-embedding-001` at 1024-d, or local `bge-m3` | Matryoshka truncation lets both share one column |
| Rerank | listwise Gemini, or local `bge-reranker-v2-m3` | precision on top of RRF without a hosted reranking service |
| Blobs | local volume, or any S3-compatible store | own async S3 client and SigV4 signer over httpx, no boto3; tested against AWS's test vectors and a server that validates signatures |
| UI | static HTML/JS, pdf.js, vis-network | no build step, no framework |

## Run

Requirements: Docker, [`uv`](https://docs.astral.sh/uv/).

```sh
cp .env.example .env            # add SYNAPTIX_GOOGLE_API_KEY (or a Vertex project)
uv sync                         # project-local Python 3.12 and dependencies in ./.venv
make infra                      # Postgres :5433, Redis :6380/:6381, S3 :9005 (non-default ports)
make migrate
make api                        # http://localhost:8000 (landing), /app/ (UI), /docs (API)
make worker                     # in a second terminal
```

Everything in containers: `docker compose --profile app up --build`.

To deploy, [`docs/deploy.md`](docs/deploy.md) puts the whole stack on one 4 GiB Azure VM (Azure
for Students credit, no card needed) behind Caddy with automatic HTTPS. Only ports 80 and 443
are open, secrets live in `.env`, migrations run once before the app starts, and a cron job takes
nightly backups. Users bring their own Gemini keys, so model calls cost the operator nothing.

### API in four calls

Every call carries a workspace token (your library) and, unless the server has a key of its
own, your Gemini key:

```sh
export H1="x-workspace: $(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
export H2="x-gemini-key: $GEMINI_API_KEY"
curl -H "$H1" -H "$H2" -F file=@paper.pdf localhost:8000/api/v1/documents   # 202, queued -> ready
curl localhost:8000/api/v1/query -H "$H1" -H "$H2" -H 'content-type: application/json' \
  -d '{"question": "What does it conclude about genetic algorithms?", "document_ids": ["<id>"]}'
  # {"answer": "... [1][3]", "passages": [{"n": 1, "page_start": 13, "heading_path": [...], "chunk_ids": [...]}]}
  # "stream": true gives Server-Sent Events: stage..., passages, token..., done
curl -X POST localhost:8000/api/v1/analyses -H "$H1" -H "$H2" -H 'content-type: application/json' \
  -d '{"kind": "study_guide", "document_ids": ["<id>"]}'                  # or "comparison" with two ids
curl -X POST -H "$H1" -H "$H2" localhost:8000/api/v1/documents/<id>/graph   # entity graph, cached
```

`GET /documents/{id}/chunks/{chunk_id}` returns the page elements (with bboxes) behind a
citation, which is what the UI highlights. Set `SYNAPTIX_API_KEYS=key1,key2` to also put the
whole instance behind `Authorization: Bearer`; the UI asks for the key once and remembers it.

### Hosting it for other people

Synaptix is designed to be hosted for strangers at no model cost to the operator.

- **Anonymous workspaces.** Each browser generates a 256-bit token on its first visit, and the
  token is the library: every document, chunk, figure and analysis is scoped to it through two
  checks that all routes share, one for reading and a stricter one for changing. Only its SHA-256 is stored, so a copy of the database
  grants no access. The app shares it as a library link with the token after the `#`, which
  browsers never send, so it stays out of server logs. A document in another workspace is a
  404, not a 403. Uploads are
  deduplicated per workspace, since a global content hash would hand one user's upload to
  another.
- **Bring your own key.** A user's Gemini key stays in their browser and travels as a header.
  For ingestion it rides in the job payload as a `SecretStr`, whose repr is masked (arq logs job
  arguments). The queue Redis has no persistence and the worker keeps no job results, so the key
  is gone when the job ends; it is never written to Postgres. Each key gets its own client and
  concurrency limit, so one user's burst can't starve another's. On a public instance leave
  `SYNAPTIX_GOOGLE_API_KEY` unset, and requests without a key are refused before anything is
  queued.
- **Abuse limits.** Anyone can create a workspace, so upload size, page count, documents per
  workspace, and bytes per workspace and in total are capped (`SYNAPTIX_MAX_UPLOAD_MB`,
  `_MAX_PAGES`, `_MAX_DOCUMENTS_PER_WORKSPACE`, `_MAX_WORKSPACE_BYTES`, `_MAX_TOTAL_BYTES`).
- **Filtered vector search that doesn't starve small workspaces.** HNSW finds the nearest
  vectors in the whole table and filters by workspace afterwards, so a small workspace can get
  fewer results than it has. Searches use pgvector's iterative index scan (`strict_order`). A
  test forces the index plan, shows a workspace holding 1,000 matching chunks getting fewer than
  the 10 results asked for, then shows search returning all 10.
- **No locks held across model calls.** A read transaction left open during a model call holds
  its locks, and a migration queued behind them blocks every other query. Every retrieval path
  ends its transaction before calling a model, a test checks it, and migrations run with
  `lock_timeout` so a blocked deploy fails fast instead of freezing the app.
- **Invite links.** An operator can give someone a link that spends a demo key instead of
  theirs: a pass allows a number of questions and one small upload, expires, and can be revoked.
  Only the code's SHA-256 is stored, each question is charged in one conditional `UPDATE` and
  refunded if the model fails, and a daily budget across all passes keeps them under the key's
  quota. A valid pass also opens a read-only sample library, whose suggested questions are
  answered once and cached for every pass. The demo key is never used without a pass.
  `docs/deploy.md` (step 7) sets it up.

These guarantees are tested in `tests/test_workspaces.py`, the passes in
`tests/test_passes.py` and `tests/test_demo_access.py`.

### Retrieval

A question is rewritten into two more queries, grounded in the titles of the documents being
searched. All three are embedded as queries, and each runs a dense search (pgvector cosine,
HNSW) and a keyword search (Postgres full-text, GIN). The keyword search ORs the terms: ANDing
them matched no chunk at all for a typical question. The six rankings are fused with reciprocal
rank fusion, the top 40 are graded listwise by the model (or a local cross-encoder), and the best
8 become the context, with a chunk replaced by its section when the section is short. The answer
cites `[n]` markers that map back to page ranges, heading paths and element kinds.

### Study guides and comparisons

Every agent returns a Pydantic model whose items list the passage numbers they rest on, and
numbers the model was never shown are dropped before the result is stored. A study guide runs in
two stages, outline then practice. The outline maps over every chunk of the document in batches
and merges the results, because top-k retrieval would drop the tail. Practice questions are then
set from the outline, using retrieval facets such as "worked examples, solved problems and
numerical calculations". A comparison retrieves the same facets from each paper. Each run is a
row in `analysis_runs` that keeps the passages each stage used.

### Cost

Vision OCR dominates the cost of ingesting scanned material, so scanned pages are transcribed
`SYNAPTIX_OCR_BATCH_PAGES` (default 6) to a request, each image labelled so the indexed replies
can't misalign. A fully scanned 33-page deck takes 6 requests instead of 33. Pages with a text
layer never reach a vision model.

### Resilience

`app/llm/client.py` gives every model attempt a deadline: a model that misses it, or returns 503,
fails over to the next in the chain and is tried last for the next 30 seconds, so the following
stages of the same question don't wait on it again. On 2026-12-01, before this, one call held a
question for 344.7 s; the same question now takes 5-6 s. Query expansion and reranking are
optional, each with a total budget, and are skipped rather than waited for. Transport errors are
retried in place, per-minute rate limits are waited out (up to three in a row, in workers) using
the API's own `retryDelay`, and daily-quota 429s fail over to the next model in
`SYNAPTIX_LLM_FALLBACK_MODELS`. Enrichment degrades per element (a figure that can't be described
keeps its caption) instead of failing the document, and a failed query expansion falls back to
the question alone. A document or analysis that can't be stored or queued after its row is
committed, or whose job is cancelled, ends in `failed` with a message to try again, and a worker
starting up fails any document a dead worker left mid-ingest.

## Operating it

**Observability.** Prometheus metrics are served on internal ports (API `:9100`, worker
`:9101`), never the public one:

- requests by route template, method and status, with latency (templates rather than raw paths,
  which would create a time series per document id);
- model calls by model, operation and outcome (`ok`, `failover`, `rate_limited`, `error`), with
  latency, and tokens by the model that served each call;
- job outcomes and durations, time per ingestion stage, queue depth (the workers' scaling
  signal), and answer-cache hits, misses and coalesced requests.

Every answer reports the tokens it used, and ingested documents and analysis runs record theirs.
A request's `x-request-id` appears on every log line, is returned to the client, and follows the
jobs it queues into the worker's logs. Set `SYNAPTIX_LLM_PRICES_PER_MTOK` to report cost as well;
there is no default, because a stale price would report a wrong cost.

`make stack` runs everything with Prometheus (`localhost:9090`) and Grafana (`localhost:3000`,
dashboard provisioned). Prometheus finds every API replica and worker through Docker's DNS, so
scaling needs no config change. The dashboard goes from traffic, errors and tail latency, to
routes, status codes and the answer cache, to model calls and tokens, to jobs and ingestion
stages. Nine alert rules each say what to do, and `promtool` tests them against synthetic series
in both directions: each fires on its condition and stays quiet otherwise (`make alerts-test`,
also in CI).

**Capacity.** On a 4-core laptop, one API process serves about 260 authenticated reads and 325
cached answers per second, and four processes sharing two physical cores about 550 and 670. Two
changes, each benchmarked against its parent commit, took database reads from 370 to 623 req/s
(p99 639 to 182 ms) and cached answers from 443 to 748 req/s (p99 220 to 123 ms) at 4 processes.
An uncached question costs about 19k input tokens and 10-20 s, three quarters of the tokens in
reranking. [`docs/capacity.md`](docs/capacity.md) turns the measurements into a scaling plan:
per-replica throughput, where each limit is, what changes at each order of magnitude and the
metric that says when. `uv run python -m bench.run` reproduces the throughput numbers.

**Protection.** Per-workspace and per-IP token buckets (one atomic Lua script in Redis, on
Redis's clock, so all replicas enforce one limit) return `429` with `Retry-After`. Each replica
caps model-backed requests in flight and refuses the excess with an immediate `503 Retry-After`
instead of queueing. Identical questions in flight on a replica collapse into one model call, and
repeats are answered from Redis alone: the cache key includes a per-workspace library version
that is replaced whenever a document becomes ready or is deleted, so a hit needs no database read
and answers from before a change are never served. The cache fails open and runs in its own
evicting Redis, separate from the job queue, which never evicts.

**Security.** Everything a stranger can send is validated: workspace tokens, keys, request ids
and filenames against allowlists, and every body field is bounded. Rate limits apply per
workspace and per client IP, uploads are capped in bytes per workspace and in total, and failed
uploads are purged after a day. Each PDF is parsed in a child process under kernel memory and CPU
limits. Document text is fenced with a per-call nonce in every prompt, and model output is
validated (citations, evidence numbers, length) and rendered through DOMPurify under a strict
CSP. In production the API, worker and Caddy containers run read-only with all Linux
capabilities dropped (Caddy keeps only `NET_BIND_SERVICE`). [`SECURITY.md`](SECURITY.md) has the
threat model, each defence and the remaining risks.

## Develop

```sh
make test                            # the test suite (DB-backed tests skip if Postgres is down)
make lint                            # ruff
uv run python -m eval.run            # retrieval metrics on eval/golden.jsonl (hit@k, MRR, terms)
uv run python -m eval.run --answers  # also generate answers and grade faithfulness/correctness
uv run python -m eval.run --ablation # dense vs BM25 vs hybrid vs reranked -> eval/ablation.md
uv run python -m bench.run           # per-replica throughput, CPU-pinned -> bench/results.md
uv sync --extra local                # adds sentence-transformers for local embeddings and reranking
```

CI (`.github/workflows/ci.yml`) runs lint, migrations and the tests against Postgres, Redis and
an S3 server, builds the image, audits the locked dependencies with pip-audit and tests the
alert rules. Configuration is entirely through `SYNAPTIX_*` environment variables (see
`app/core/settings.py`). The original prototype is kept in `legacy/` for reference.
