2026-11-20, AMD Ryzen 5 3500U with Radeon Vega Mobile Gfx. Server on CPUs 0-3, oha:1.16.0 on CPUs 4-7, 64 connections. Medians of 3 runs of 15s after a warm-up run.

| processes | path | req/s | req/s range | p50 ms | p99 ms | success |
|---|---|---:|---:|---:|---:|---:|
| 1 | framework floor | 4608 | 4366-4740 | 12.2 | 26.6 | 1.000 |
| 1 | authenticated DB read | 262 | 244-280 | 239.3 | 372.0 | 1.000 |
| 1 | cached answer | 325 | 321-328 | 194.5 | 260.7 | 1.000 |
| 4 | framework floor | 8699 | 8418-8712 | 6.3 | 14.6 | 1.000 |
| 4 | authenticated DB read | 547 | 508-660 | 123.0 | 230.5 | 1.000 |
| 4 | cached answer | 667 | 640-702 | 91.1 | 205.9 | 1.000 |
