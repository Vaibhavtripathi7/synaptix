"""Prometheus metrics.

Each container runs one process and scales by adding replicas, so the default single-process
registry is right. Labels only take bounded values (route templates rather than raw paths,
model names from config): a label fed UUIDs or scanners' probe paths would create a time series
per value."""

from prometheus_client import Counter, Gauge, Histogram

_FAST = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60)
_SLOW = (0.1, 0.25, 0.5, 1, 2, 4, 8, 16, 32, 64, 128)

HTTP_REQUESTS = Counter(
    "synaptix_http_requests_total", "HTTP requests handled", ["route", "method", "status"]
)
HTTP_LATENCY = Histogram(
    "synaptix_http_request_duration_seconds",
    "Time to response headers",
    ["route", "method"],
    buckets=_FAST,
)
HTTP_IN_FLIGHT = Gauge("synaptix_http_in_flight", "Requests currently being handled")

LLM_CALLS = Counter(
    "synaptix_llm_calls_total", "Model calls by outcome", ["model", "op", "outcome"]
)
LLM_LATENCY = Histogram(
    "synaptix_llm_call_duration_seconds", "Model call latency", ["model", "op"], buckets=_SLOW
)
LLM_TOKENS = Counter("synaptix_llm_tokens_total", "Tokens by model and kind", ["model", "kind"])

JOBS = Counter("synaptix_jobs_total", "Background jobs by outcome", ["job", "outcome"])
JOB_LATENCY = Histogram(
    "synaptix_job_duration_seconds", "Background job duration", ["job"], buckets=_SLOW
)
INGEST_STAGE = Histogram(
    "synaptix_ingest_stage_duration_seconds", "Time per ingestion stage", ["stage"], buckets=_SLOW
)
QUEUE_DEPTH = Gauge("synaptix_queue_depth", "Jobs waiting to be picked up")
ANSWER_CACHE = Counter(
    "synaptix_answer_cache_total",
    "Answer lookups: hit, miss, or coalesced onto a leader",
    ["result"],
)
