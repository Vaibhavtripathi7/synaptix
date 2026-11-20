# Capacity model

How much load Synaptix handles, where it breaks, and what changes at each order of magnitude.
Every number here was measured on this codebase; `bench/run.py` reproduces the throughput table.

## Two kinds of request

A request either reaches the model or it does not, and the two differ by four orders of magnitude.

| | answered from our own state | reaches the model |
|---|---|---|
| examples | library listing, document pages, figures, **cached answers** | an uncached question |
| cost | one Redis round trip, one indexed query | 3 model calls, **~19k input tokens**, 10-20 s |
| scales with | API replicas | the model provider's capacity, and the caller's quota |

The design follows from that split: keep the first kind cheap and stateless, and turn as much
traffic as possible into the first kind.

## Per-replica throughput (measured)

One API process is one replica (one process per container, scaled by adding containers).
Measured on a Ryzen 5 3500U laptop (4 cores, 8 threads): the server pinned to CPUs 0-3, which
are two physical cores, and the load generator (oha 1.16.0) to CPUs 4-7, with 64 connections.
Each figure is the median of three 15 s runs after a warm-up run; `bench/results.md` has the
ranges.

| path | 1 process | 4 processes | p99 at 4 |
|---|---:|---:|---:|
| framework floor (`/healthz`) | 4,608 req/s | 8,699 req/s | 15 ms |
| authenticated database read | 262 req/s | 547 req/s | 231 ms |
| cached answer | 325 req/s | 667 req/s | 206 ms |

An authenticated read pays for the workspace check, the rate-limit script in Redis (a workspace
bucket and an IP bucket), an indexed query and response validation. A cached answer is served
from Redis alone (the workspace's library version, then the answer), which is why it outruns a
database read. Four processes don't reach 4x here: they share two physical cores, and Postgres
and Redis run unpinned on the same machine as the server and the load generator. On separate
hosts API replicas scale close to linearly, since they share no state.

### What moved these numbers

Each change below was re-measured on 2026-11-20 by benchmarking its parent commit and the commit
itself back to back, with the same method, at 4 processes:

| commit | before | after |
|---|---:|---:|
| `984bf64`: list documents as plain rows instead of ORM entities, drop `pool_pre_ping` and recycle connections by age, size the pool for a replica's concurrency (5+10 -> 20+10), defer the `graph` column | 370 req/s, p99 639 ms | 623 req/s, p99 182 ms |
| `10b848c`: serve cache hits from Redis alone, keyed by a per-workspace library version | 443 req/s, p99 220 ms | 748 req/s, p99 123 ms |

The first commit made several changes at once, so its row is their combined effect; the
profiling behind it found building ORM entities to be the largest per-request cost. Before the
second, a hit still read the searched documents' versions from Postgres, so a cached answer was
slower than a plain database read. Later features add work to these paths, so the two tables
are not comparable with each other.

Even as medians, runs vary by about 10% on this laptop: two runs of the current code on the
same evening measured 608 and 547 req/s for the database read at 4 processes. Compare numbers
from one run.

Measured and **rejected**:

- *Returning cached bytes without re-validating them.* 21x faster for that step (63 us -> 3 us),
  but that is ~1% of a 5 ms request. Not worth a second code path.
- *docker-proxy on the published Postgres port.* Suspected; measured at under 2%.
- *Re-enabling asyncpg's prepared-statement cache.* Worth ~12% of read throughput, but it breaks
  on migrations applied while workers run, and is incompatible with pgbouncer in transaction
  mode. Kept off.

## The model path

One `brief` question, measured end to end (19,068 input tokens in all):

| stage | input tokens | share |
|---|---:|---:|
| query expansion | 108 | 1% |
| listwise reranking of 40 passages | 14,317 | **75%** |
| answer generation | 4,643 | 24% |

Throughput on this path is set by latency, not CPU. Each replica admits at most
`SYNAPTIX_MAX_INFLIGHT_MODEL_REQUESTS` model-backed requests (default 64) and refuses the rest
with `503 Retry-After`. By Little's law, 64 in flight at ~15 s each is roughly **4 uncached
questions per second per replica**. Raising the cap is cheap in memory (the work is I/O-bound),
so the real ceiling is the provider.

Two properties keep that ceiling from being ours:

- **Bring-your-own-key spreads the provider bottleneck across users.** Each user's key has its
  own quota and gets its own client and concurrency limit, so the model capacity available grows
  with the number of users instead of being one shared allowance.
- **Per-document work is computed once.** Study guides, summaries and entity graphs are stored
  after the first request and served as reads. Only free-form questions cost model time per
  request, and repeats of those are cached, with identical concurrent questions coalesced into
  one model call.

## Scaling by order of magnitude

Each stage names its trigger, the metric that says it is time, rather than a date.

**Up to ~500 req/s (now).** One Postgres, a queue Redis, a cache Redis, N API replicas behind a
load balancer, workers scaled on `synaptix_queue_depth`.
*Triggers for the next stage:* connections (each replica holds up to 30, pool 20 plus overflow
10, so a fourth replica exceeds Postgres's default 100) and **a second host**. On one machine
source PDFs and figures can live on a local volume; across machines they cannot, because a
worker cannot read a file another host received. `SYNAPTIX_STORAGE_BACKEND=s3` moves them to any
S3-compatible store (S3, R2, GCS interop), after which no state lives on an API or worker host
at all. The client is a small async S3 implementation over httpx with its own SigV4 signer,
tested against AWS's published signatures and a server that validates them. The viewer's
ranged reads are passed through, so a 50 MB PDF is still fetched a page at a time.

**~5,000 req/s.** pgbouncer in transaction mode in front of Postgres (already compatible: the
statement cache is off). A read replica for retrieval queries. Size the cache Redis from the
observed hit ratio (`synaptix_answer_cache_total`).
*Trigger:* Postgres CPU on the primary, or cache evictions rising while the hit ratio falls.

**~50,000 req/s.** Postgres is already off the cache-hit path: a hit reads the workspace's
library version and the answer from Redis, and a document becoming ready or being deleted
replaces that version, so there is no database read to validate freshness. What remains is
Redis itself: Redis Cluster for the cache and rate limits (both keyed by workspace, so they
shard naturally). Serve the static UI from a CDN, and move figures to short-lived signed URLs so
the edge can cache them (today they are fetched with a header, which a CDN can't cache).
*Trigger:* Redis CPU or memory on the cache instance.

**Toward 1,000,000 req/s.** For reads and cached answers this is a matter of fleet size. At
~325 cached answers per API process, that is about 3,100 processes, and with three Redis
operations per cached answer (rate limit, library version, answer) at ~100k operations per
shard, about 30 shards, spread across regions. Uncached questions don't scale this way under
any design: at ~19k tokens each, a million per second would be ~19 billion tokens per second,
beyond what model providers serve. At that scale the product has to be mostly cache hits and
precomputed per-document artifacts, which is what the model path above is built around.

## Protection already in place

- Per-workspace and per-IP token buckets (`model`, `upload`, `read`) run as one atomic Lua
  script in Redis, on Redis's clock, so N replicas enforce one limit: `429 Retry-After`.
- Per-replica admission control on model-backed requests: an immediate `503 Retry-After`
  instead of an unbounded queue.
- API processes never sleep on a provider rate limit inside a request; they fail over to the
  next model. Only workers wait.
- The answer cache fails open (a cache outage costs latency, not availability) and is excluded
  from readiness, so a cache blip cannot pull every replica out of the load balancer. Library
  versions expire after ten minutes, which bounds how long a failed invalidation (the cache
  unreachable at the moment a document changed) can serve answers from before the change.
- The queue Redis never evicts; the cache Redis always may. They are separate instances for that
  reason.
- No database transaction is held across a model call, and migrations run with `lock_timeout`,
  so a schema change cannot queue the whole application behind a slow request.
