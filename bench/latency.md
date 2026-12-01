# Question latency, stage by stage

Produced by `uv run python -m bench.latency`. Real model calls on the free tier; one row per
question. Times in seconds. "models" is expand / rerank / answer.

### Each model alone: gemini-3.5-flash-lite

| question | expand+search (s) | rerank (s) | first_token (s) | answer (s) | models | calls |
|---|---|---|---|---|---|---|
| What is the power factor of an RL circui | 2.2 | 3.3 | 1.1 | 1.3 | gemini-3.5-flash-lite / gemini-3.5-flash-lite / gemini-3.5-flash-lite | 3 |
| What happens at resonance in a series RL | 3.9 | 2.6 | 1.2 | 1.8 | gemini-3.5-flash-lite / gemini-3.5-flash-lite / gemini-3.5-flash-lite | 3 |
| How is the phasor diagram of a series RC | 1.8 | 3.3 | 1.4 | 1.4 | gemini-3.5-flash-lite / gemini-3.5-flash-lite / gemini-3.5-flash-lite | 3 |

### A smaller rerank input: 20 candidates x 600 characters, on lite

| question | expand+search (s) | rerank (s) | first_token (s) | answer (s) | models | calls |
|---|---|---|---|---|---|---|
| What is the power factor of an RL circui | 2.4 | 2.3 | 1.7 | 2.0 | gemini-3.5-flash-lite / gemini-3.5-flash-lite / gemini-3.5-flash-lite | 3 |
| What happens at resonance in a series RL | 1.6 | 2.0 | 1.4 | 2.0 | gemini-3.5-flash-lite / gemini-3.5-flash-lite / gemini-3.5-flash-lite | 3 |
| How is the phasor diagram of a series RC | 2.1 | 2.1 | 0.9 | 1.0 | gemini-3.5-flash-lite / gemini-3.5-flash-lite / gemini-3.5-flash-lite | 3 |

### Each model alone: the other two (2026-12-01, 23:18 IST)

- `gemini-3.5-flash` alone: the first call returned 503 ("high demand"), the next call hung.
- `gemini-3-flash-preview` alone: the first call hung.
- Neither produced a single row in 8 minutes; both runs were stopped. Earlier the same evening one
  expansion call on `gemini-3-flash-preview` took 344.7 s before answering.

### Decisions

- **Every stage on `gemini-3.5-flash-lite` first**, with `gemini-3.5-flash` and
  `gemini-3-flash-preview` as fallbacks. Lite answered every stage of every question, 6-9 s end to
  end. Its answers are correct and cited (checked by reading one in full). It made 23 calls in one
  day on the dev key without a 429, so its daily limit is above the 20 recorded for the larger
  models.
- **Deadlines.** Per attempt: expansion 5 s, rerank 8 s, answer 8 s to the first token (lite's
  worst seen: 3.9, 3.3, 1.7; the margin is for a fallback model). Expansion and rerank also get a
  total budget across the chain (5 s and 8 s), because they are optional: when it runs out the
  question goes on without them. The answer has no total budget beyond its attempts.
- **Thinking left as it is.** Lite's whole answer takes 1.0-2.0 s; there is nothing to win.
- **Rerank input stays 40 x 1200.** 20 x 600 saved 0.8 s and agreed with the first lite run on 5-6 of the top 8,
  but a repeat run with unchanged settings agreed on only 5 of 8, so the difference is within
  run-to-run noise (expansion is not deterministic). It would cut rerank tokens about 4x; revisit
  once the eval re-run exists, since only an eval can show the recall cost.

### After: lite first, then flash and flash-preview, with deadlines

| question | expand+search (s) | rerank (s) | first_token (s) | answer (s) | models | calls |
|---|---|---|---|---|---|---|
| What is the power factor of an RL circui | 1.8 | 3.1 | 1.2 | 1.3 | gemini-3.5-flash-lite / gemini-3.5-flash-lite / gemini-3.5-flash-lite | 3 |
| What happens at resonance in a series RL | 2.0 | 3.9 | 0.7 | 1.6 | gemini-3.5-flash-lite / gemini-3.5-flash-lite / gemini-3.5-flash-lite | 3 |
| How is the phasor diagram of a series RC | 2.0 | 3.0 | 1.0 | 1.1 | gemini-3.5-flash-lite / gemini-3.5-flash-lite / gemini-3.5-flash-lite | 3 |
