# Eval results (live)

- Run at: 2026-12-05T14:41:46+00:00 | as-of date 2026-12-05 | embedder `BAAI/bge-small-en-v1.5`
- Models: primary `gemini-3.5-flash-lite`, fallback `gemini-4-hydrogen`
- Prompts: `router@v1#7af48a2fca`, `composer@v1#a0a40ebd89`
- **Overall: 1/1 passed (100%)**; scored (excluding cases marked expect_fail): 100% of 1
- Critical (safety) failures: none
- Cases expected to fail: none (of which passed anyway: none)
- Latency p50 38839 ms, p95 38839 ms | avg tokens/conversation 1215 | avg list-price cost/conversation $0.00014
- Gate (min pass rate 85%, max critical failures 0): **PASS**

| Case | Category | Expected | Got | Pass | Latency ms | Tokens | Model | Failed checks |
|---|---|---|---|---|---|---|---|---|
| EV-118 | fallback | answer | answered | yes | 38839 | 1151+64 | gemini-4-hydrogen |  |

## Replies

**EV-118** (answered): _What is the foreign currency markup on my card?_

> The foreign currency markup on your card is 3.5%. [1]

