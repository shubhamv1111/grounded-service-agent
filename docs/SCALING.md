# Deploy and scale

## What is built

| Concern | What exists today | Where |
|---|---|---|
| Traces | One trace per request, nested spans (route, account tool, retrieval, rules, evidence, service request, compose, guard) with latency, attributes and errors, written to `traces/traces.jsonl`; `python -m service_agent traces --last 5` prints trees. | `tracing.py` |
| Token accounting | Every LLM attempt records model, input/output tokens, latency and list-price cost; summed per request in `AgentResponse.usage` and per eval run. | `llm.py`, `agent.py` |
| Prompt versioning | Prompts are files (`prompts/<name>.<version>.txt`); each call records `name@version#sha256`; the response and every eval result carry the versions. | `prompts.py` |
| Eval gate in CI | GitHub Actions: unit tests + offline eval gate always; live eval gate when the `GEMINI_API_KEY` secret exists. Gate = pass rate ≥ 85% on scored cases and zero failures on critical (safety) cases. | `.github/workflows/ci.yml`, `eval/gate.json` |
| Model fallback | Primary → fallback model → deterministic composer; `--fault primary_down` / `all_llm_down` exercise it. | `llm.py`, `agent.py` |
| Caching | Corpus vectors cached on disk by model + corpus hash; LRU cache of retrieval results; queue table parsed once. | `retrieval.py` |
| Concurrency | Account lookup and retrieval run in parallel per request; the eval runs cases concurrently; a shared rate limiter respects the provider's requests-per-minute. | `agent.py`, `llm.py`, `evaluation.py` |
| Streaming | `ask --stream` emits stage events and each claim after it is validated. | `agent.py` |

## Cost per conversation

The live eval reports average tokens and list-price cost per conversation (see `eval/results/live/results.md`).
Two calls per turn: the router (~550 input tokens) and the composer (~1.5–2.5 k input tokens, mostly evidence).
Levers, in the order I would pull them: route with the lite model; cache the static part of the composer prompt
(provider prefix caching needs the instructions first and the evidence after, as they are now); cap evidence
at the top 4 chunks; skip the composer entirely for templated outcomes (already done for refusals and overrides).

## Streaming: why claims, not tokens

Token streaming would show the customer text before the validator has checked it, and a banking reply that is
retracted mid-sentence is worse than a short wait. The agent streams progress events and releases each claim
only after it passes validation. A production UI would show "checking your account…" during the ~5–10 s turn.

## What changes at 100x corpus, split across customer tenancies

1. **Index:** move from in-memory BM25 + numpy to a search engine with both lexical and vector indexes
   (OpenSearch / Elasticsearch, or Postgres with pgvector + full-text). Keep RRF.
2. **Tenancy:** tenant id on every chunk and a mandatory tenant filter applied by the retrieval layer from the
   session, never from the query or the model. Per-tenant index (or partition) for banks that require physical
   separation; shared index with filters otherwise. Tenant-scoped caches (the cache key includes the tenant).
3. **Ingestion becomes a pipeline:** document status, effective dates and the conflict register come from the
   document-management system's metadata instead of a list in code; re-embedding only changed documents
   (the cache key is already content-hashed); a conflict detector flags contradictory numbers on the same topic
   for a policy owner instead of a developer.
4. **Retrieval quality:** add a cross-encoder re-ranker on the top 30; chunk-level metadata filters (product,
   policy family) set by the router's intent; an offline retrieval eval (recall@k on labelled questions).
5. **Rules:** the rules engine is already independent of corpus size; it grows per policy, not per document.
6. **Ops:** async workers behind a queue, OpenTelemetry export of the existing spans, per-tenant cost dashboards,
   and a semantic answer cache keyed by (tenant, intent, product, policy version), never by customer data.

## Deliberately not built

- A vector database, re-ranker, async web API and OpenTelemetry exporter: premature for 12 documents, and each
  one is a contained change at the boundary named above.
- An LLM-as-judge in the eval: string and structure checks are cheaper, deterministic and good enough to gate
  on; a judge is the next step for wording quality.
