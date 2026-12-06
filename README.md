# Grounded service agent for card queries

**Demo video (8 min 43 s):** [Google Drive](https://drive.google.com/drive/folders/1FTOPM3eOv5iwigX8i40FpSxZk2KvrJva?usp=sharing)

## What I built

A card-service agent that answers a customer's question only from the 12 supplied policies and that customer's
account state, cites every factual sentence, and refuses and routes when the corpus does not cover the question.
The design rule is **code decides, the LLM understands and writes, and code checks everything it writes**: a
deterministic rules engine makes every policy decision and computes every figure (fee waivers, mandatory limit
declines with POL-GOV-009 reason codes, thin-file caps, routing queues); hybrid retrieval (hand-written BM25 +
local BGE-small embeddings, fused with RRF) supplies policy text; Gemini classifies the question and words the
answer as claims, and a validator deletes any claim whose source was not given to the model, whose quote is not in
that source, or whose numbers are not in the cited evidence. Both supplied tools are implemented to contract; the
account tool's deliberate timeouts are retried behind a circuit breaker and, if they persist, produce a designed
"degraded" reply. Every request is traced (spans, tokens, cost, latency, errors, prompt version), and a 38-case eval
(12 seed + 26 own) gates CI.

**Results** (`eval/results/live/results.md`, Gemini 3.5 Flash Lite + Gemini 4 Hydrogen fallback):
**36/38 cases pass (95%); 97% of the 36 scored cases; zero critical (safety) failures; gate PASS.** The two failures are reported, not hidden: EV-122 (two requests in one message, marked expected-to-fail: the router flagged low confidence and routed to GENERAL, which is what POL-SVC-006 asks for) and EV-118, where the fallback model returned a real HTTP 503 during the run, so the third tier (verbatim policy text) answered correctly; a rerun of EV-118 alone passed on the fallback model (`eval/results/live-rerun-EV-118/`). Average 1484 tokens and $0.00020 (assumed list price) per conversation; p50 latency 26.4 s in the eval, mostly our own rate limiter queueing calls under the free-tier quota.
Offline (no LLM, deterministic path, what CI always runs): 38/38 pass, gate PASS.

## What I deliberately did not build, and why

- **A model-driven tool loop.** The model never calls tools: the session fixes the customer id and the rules engine
  decides every side effect. In a regulated flow each action must be explainable by a rule; this also makes the
  corpus injection harmless even if a model were fooled.
- **An approve path for limit increases.** Income, days-past-due and debt-burden data are not in the account record,
  so the agent applies only the non-discretionary declines (POL-CRD-001 s.3) and refers the rest to CREDIT_OPS.
- **Token streaming.** Unvalidated text must not reach a bank customer; `--stream` emits stage events and claims
  only after validation.
- **Vector database, re-ranker, web API, OpenTelemetry exporter.** Premature at 12 documents; each is a contained
  change at a boundary described in `docs/SCALING.md`.
- **Multi-intent handling.** One intent per message (EV-122 documents the gap).

## What I would do next, given another day

1. A labelled retrieval set (recall@k) and paraphrase variants of every eval case; today's eval checks the
   pipeline end to end but not retrieval on its own.
2. A claim-level entailment check (cheap LLM judge) for conclusions that add no number.
3. Multi-intent splitting in the router; route with the lite model and compose with a stronger one.
4. Conflict detection at ingestion (same topic, different number across documents) feeding the conflict register
   for a policy owner, instead of a list in code.

## What I would not trust, and how you would find out

- **A wrong conclusion from a correct quote** passes validation if it adds no new number. High-risk conclusions
  come from the rules engine; free-text policy answers rely on the model. *Find out:* read the replies in
  `eval/results/live/results.md`; add paraphrased cases.
- **Router misclassification**, e.g. a dispute read as a general policy question: the answer is right but no
  DISPUTES request is raised. *Find out:* `traces` shows the intent per request; one eval case per queue exists,
  not one per phrasing.
- **String-based eval checks**: a polite wrong answer that contains the expected phrase passes.
- **Assumptions**: pinned clock `AS_OF_DATE=2026-12-05` (CUST-2001's 6-month bar ends 19 Dec 2026);
  `sla_hours` counts a working day as 24 h; thin-file ignores bureau data we do not have; costs use assumed list
  prices. *Find out:* change `AS_OF_DATE` and rerun; each assumption is named in `docs/ARCHITECTURE.md`.
- **Latency under the free tier**: the eval's p50 is dominated by our own rate limiter queueing calls to stay
  under 15 requests/minute, not by the model.

## Architecture

```mermaid
flowchart LR
    Q[question + session customer_id] --> R[Route: LLM, keyword fallback]
    R --> A[get_account_state: retry + breaker]
    R --> H[Hybrid retrieval: BM25 + BGE + RRF]
    A --> RU[Rules engine: decisions + figures]
    H --> EV[Evidence pack]
    RU --> EV
    RU --> T[raise_service_request: queue from rules]
    T --> EV
    EV --> C[Compose: LLM claims with source + quote]
    C --> V[Validate: source, quote, numbers, forbidden content]
    V --> OUT[Cited reply + JSON + trace]
```

Execution flow, tool design, design decisions and trade-offs: [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).
Failure modes and what the customer sees: [`docs/FAILURE_MODES.md`](docs/FAILURE_MODES.md).
Deploy and scale (caching, cost, streaming, concurrency, 100x corpus and tenancy): [`docs/SCALING.md`](docs/SCALING.md).
Traces for a handful of requests: [`docs/SAMPLE_TRACES.md`](docs/SAMPLE_TRACES.md).

| Component | Files |
|---|---|
| Orchestration | `service_agent/agent.py`, `service_agent/router.py` |
| Logic | `service_agent/rules.py`, `service_agent/validator.py`, `service_agent/corpus.py`, `service_agent/retrieval.py` |
| Tools | `service_agent/tools.py` |
| LLM, prompts, tracing | `service_agent/llm.py`, `prompts/`, `service_agent/prompts.py`, `service_agent/tracing.py` |
| Evaluation | `eval/cases.csv`, `eval/gate.json`, `service_agent/evaluation.py`, `.github/workflows/ci.yml` |

## Setup and run

Python 3.12+ (developed on 3.14).

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt      # Windows; use .venv/bin/python elsewhere
cp .env.example .env                                         # then set GEMINI_API_KEY
```

```bash
python -m service_agent ask CUST-2000 "My annual fee was charged, I thought it was waived. Can you check?"
python -m service_agent ask CUST-2002 "Someone used my card at a shop I have never been to." --stream
python -m service_agent ask CUST-2001 "Was my annual fee waived?" --fault account_timeout
python -m service_agent ask CUST-2007 "What is the foreign currency markup?" --fault primary_down
python -m service_agent traces --last 3          # span trees with tokens, cost, latency
python -m service_agent ingest                   # what was quarantined / superseded at ingestion
python -m pytest -q                              # 39 unit tests, no network
python -m service_agent --llm off eval --gate    # deterministic eval gate (no key needed)
python -m service_agent eval --gate              # live eval gate (~80 LLM calls)
```

The first run downloads the BGE-small embedding model (~70 MB) into `.cache/`. Set `EMBEDDER=hashing` to skip it.
