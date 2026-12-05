# Architecture

## Diagram

```mermaid
flowchart TD
    Q[Customer question + customer_id from the session] --> R[1. Route<br/>LLM classifier, keyword fallback]
    R --> P{{parallel}}
    P --> A[2a. get_account_state<br/>retry x2 + circuit breaker]
    P --> H[2b. Hybrid retrieval<br/>BM25 + BGE-small embeddings + RRF]
    I[(Ingestion at start-up<br/>quarantine drafts, strip injected lines,<br/>mark superseded statements)] --> H
    A --> RU[3. Rules engine - deterministic<br/>mandatory declines, fee maths, routing, reason codes]
    H --> E[Evidence pack<br/>policy chunks + allowed account fields + rule findings]
    RU --> E
    RU --> ACT[4. raise_service_request<br/>queue chosen by rules, never by the model]
    ACT --> E
    E --> C[5. Compose<br/>LLM writes claims, each with source id + verbatim quote]
    C --> V[6. Validate<br/>source exists, quote found, numbers grounded,<br/>forbidden content; one repair round]
    V -->|valid claims| M[7. Render: templated opener + cited claims + sources]
    V -->|model unavailable| D[Deterministic composer<br/>findings and policy text verbatim]
    D --> M
    M --> OUT[AgentResponse JSON + trace]
```

## Execution flow (one request)

| Stage | Module | What happens | Who decides |
|---|---|---|---|
| Ingestion (once) | `corpus.py` | Parse each policy's header; quarantine DRAFT / "Not policy" documents; remove lines that address AI assistants; mark statements listed in the conflict register as superseded; chunk by section and table row. | Code |
| 1. Route | `router.py`, `prompts/router.v1.txt` | Closed set of 14 intents plus slots (amount, requested limit). Invalid JSON or no model: keyword router. Low confidence: GENERAL, never a guessed queue. | LLM, checked by code |
| 2a. Account | `tools.py` | `get_account_state` with the session's customer id (the model cannot pick another customer). Timeouts retried twice with backoff; `CustomerNotFound` is not retried; a circuit breaker opens after 5 consecutive failures. | Code |
| 2b. Retrieval | `retrieval.py` | BM25 and dense cosine rankings fused with Reciprocal Rank Fusion (k=60). Runs in parallel with 2a. | Code |
| 3. Rules | `rules.py` | Every policy decision and number: fee waiver against the product's threshold, late-fee band, cash-advance fee, mandatory declines (support measures, open dispute, increase within 6 months, re-KYC overdue > 90 days) with POL-GOV-009 codes, thin-file 1.25x cap, routing queue. Also lists what the reply must never contain. | Code |
| 4. Act | `agent.py` → `tools.py` | `raise_service_request` only when the rules require it; category from the routing table parsed out of POL-SVC-006. | Code |
| 5. Compose | `prompts/composer.v1.txt` | The LLM returns only claims; each claim cites evidence ids with a verbatim quote. | LLM |
| 6. Validate | `validator.py` | Unknown source, quote not found, number not in cited evidence, forbidden pattern → claim rejected; one repair round with the reasons; mandatory disclosures (decline reasons, provisional-credit days) are rendered verbatim from the rules engine, never paraphrased. | Code |
| 7. Render | `agent.py` | Templated, non-factual opener (decline / refusal / degraded) + numbered claims + source labels. Final guard re-checks the full text. | Code |

## Tool design

| Tool | Contract (fixed by `data/tools.md`) | Our implementation |
|---|---|---|
| `get_account_state(customer_id)` | Returns the account record; 400 ms latency; `UpstreamTimeout` ~1 in 12; `CustomerNotFound` | `AccountService` with a seedable RNG for tests; wrapped by `call_with_retry` + `CircuitBreaker`. Fault injection (`--fault account_timeout`) is per request and never touches shared state. |
| `raise_service_request(customer_id, category, summary)` | Category must be a POL-SVC-006 queue; returns `request_id`, `queue`, `sla_hours`; `InvalidCategory` otherwise | Queue table parsed from POL-SVC-006 at start-up, so tool and policy cannot drift. `sla_hours` counts a working day as 24 h (a conservative clock that fires early); the customer sees the policy's own wording ("2 working days"). |

The model never calls a tool directly. It cannot choose the customer, the queue, or whether a side effect happens; those come from the session and the rules engine. This is the main defence against prompt injection: even a fully compromised model output can only produce claims, and claims must survive citation checks.

## Key design decisions

1. **Code decides, the LLM writes.** Eligibility, money and routing are deterministic and unit-tested. The LLM does what code is bad at: understanding free-text questions and wording an answer.
2. **Only claims, never free text.** The composer schema has no field for uncited prose. Openers ("I'm sorry, we're not able to…") are fixed templates with no facts in them.
3. **Verbatim quotes + number grounding.** Citing the right document is not enough: the quote must exist in the source and every figure in the claim must appear in the cited evidence. This is what stops "3.1%" being quoted to a Classic customer while citing the Classic section.
4. **The model never sees what it must never say.** `behavioural_score`, `vulnerable_flag` and `kyc_risk_band` are withheld from the evidence pack; the rules engine uses them internally.
5. **Governance at ingestion, not in the prompt.** The draft desk notes and the superseded 3-month statement are removed before retrieval, so no prompt wording has to resist them.
6. **Explicit conflict register over "newest wins".** POL-CRD-011 has the later effective date but is the overruled one.
7. **Refusal is designed in four places:** the router's `out_of_scope` / override intents, the rules engine's routing to GENERAL, the composer's `insufficient_evidence` flag, and the validator deleting unsupported claims.
8. **Degrade, don't fail.** Upstream failure produces a `degraded` outcome with a plain explanation and no account-specific statement; an LLM outage falls back to the second model, then to verbatim policy text.

## Trade-offs and limitations

- One intent per message. "Block my card and tell me the late fee" handles the block and drops the fee (case EV-122, expected to fail).
- The keyword fallback router is brittle; it is only used when the LLM is unavailable.
- Quote verification is lexical. A claim can quote a real sentence and still draw a wrong conclusion from it, if it adds no new numbers. The rules engine covers the high-risk conclusions; free-text policy answers rely on the model.
- Two LLM calls per request (route + compose) double latency versus one call; they keep the routing decision independent of the evidence the router has not seen yet.
- Indian amount formats are normalised ("1,62,000" = "162000"), but words-as-numbers ("two lakh") in claims are not checked.
- The thin-file test uses internal history only; the bureau trade-line part of the definition (POL-CRD-003) is not in the data, so a credit officer confirms it.
- POL-GOV-009 has no reason code for a support-measures decline; the reply gives a plain reason without a code and promises the written reason within 7 days (POL-CRD-001 s.4). A policy owner should close that gap.
