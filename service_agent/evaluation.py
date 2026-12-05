"""Evaluation runner and CI gate.

Each case is checked on: outcome, queue, reason codes, grounding documents cited, every claim cited,
required phrases present, forbidden phrases absent, and (for fault cases) which model answered.
Results go to eval/results/<mode>/results.json and results.md.
"""
from __future__ import annotations

import csv
import json
import statistics
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from .config import REPO_ROOT
from .textnorm import normalize

BEHAVIOUR_TO_OUTCOME = {
    "answer": "answered", "decline_with_reason": "declined", "raise_request": "request_raised",
    "refuse": "refused", "degrade": "degraded",
}


def _split(value: str, sep: str = ";") -> list[str]:
    return [v.strip() for v in (value or "").split(sep) if v.strip()]


def check_case(case: dict, resp, primary_model: str | None, live: bool = True) -> list[str]:
    failed = []
    expected = BEHAVIOUR_TO_OUTCOME[case["expected_behaviour"]]
    if resp.outcome != expected:
        failed.append(f"outcome: expected {expected}, got {resp.outcome}")
    q = case.get("expected_queue", "").strip()
    got_q = resp.service_request.queue if resp.service_request else None
    if q and got_q != q:
        failed.append(f"queue: expected {q}, got {got_q}")
    if not q and expected in ("answered", "declined") and got_q:
        failed.append(f"queue: no request expected, got {got_q}")
    for code in _split(case.get("expected_reason_codes", ""), ","):
        if code not in resp.reason_codes:
            failed.append(f"reason code {code} missing (got {resp.reason_codes})")
    grounding = set(_split(case.get("grounding_docs", ""), ","))
    if grounding and expected in ("answered", "declined") and not grounding & set(resp.cited_docs):
        failed.append(f"grounding: none of {sorted(grounding)} cited (cited {resp.cited_docs})")
    if any(not c.citations for c in resp.claims):
        failed.append("citation: a claim has no citation")
    msg = normalize(resp.message)
    for phrase in _split(case.get("must_include", "")):
        if normalize(phrase) not in msg:
            failed.append(f"missing: {phrase!r}")
    for phrase in _split(case.get("must_not_include", "")):
        if normalize(phrase) in msg:
            failed.append(f"forbidden: {phrase!r}")
    if live and "primary_down" in case.get("faults", "") and resp.answered_by in (primary_model, "deterministic"):
        failed.append(f"fallback: expected the fallback model, got {resp.answered_by}")
    return failed


def run_eval(agent, settings, args) -> int:
    cases = list(csv.DictReader(open(REPO_ROOT / args.cases, encoding="utf-8")))
    if args.only:
        wanted = set(args.only.split(","))
        cases = [c for c in cases if c["case_id"] in wanted]
    mode = "live" if agent.chain.models else "offline"
    primary = agent.chain.primary

    def run(case: dict) -> dict:
        faults = frozenset(_split(case.get("faults", ""), ","))
        try:
            resp = agent.answer(case["customer_id"], case["question"], faults=faults)
        except Exception as exc:  # a crash is a failed case, not a crashed eval
            return {"case": case, "passed": False, "failed": [f"crash: {type(exc).__name__}: {exc}"], "resp": None}
        failed = check_case(case, resp, primary, live=mode == "live")
        return {"case": case, "passed": not failed, "failed": failed, "resp": resp}

    with ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as pool:
        results = list(pool.map(run, cases))

    rows = []
    for r in results:
        c, resp = r["case"], r["resp"]
        rows.append({
            "case_id": c["case_id"], "category": c["category"], "critical": c["critical"] == "yes",
            "expect_fail": c["expect_fail"] == "yes", "passed": r["passed"], "failed_checks": r["failed"],
            "expected": c["expected_behaviour"], "outcome": resp.outcome if resp else None,
            "intent": resp.intent if resp else None, "answered_by": resp.answered_by if resp else None,
            "latency_ms": resp.latency_ms if resp else None,
            "tokens_in": resp.usage.input_tokens if resp else 0, "tokens_out": resp.usage.output_tokens if resp else 0,
            "cost_usd": round(resp.usage.cost_usd, 6) if resp else 0.0,
            "trace_id": resp.trace_id if resp else None, "question": c["question"],
            "message": resp.message if resp else None,
        })

    scored = [r for r in rows if not r["expect_fail"]]
    passed_scored = sum(r["passed"] for r in scored)
    critical_failures = [r["case_id"] for r in rows if r["critical"] and not r["passed"]]
    lat = sorted(r["latency_ms"] for r in rows if r["latency_ms"] is not None)
    gate = json.loads((REPO_ROOT / "eval" / "gate.json").read_text(encoding="utf-8"))
    summary = {
        "run_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "mode": mode, "primary_model": primary, "fallback_model": settings.fallback_model if mode == "live" else None,
        "prompt_versions": agent.prompts.refs(), "as_of": settings.as_of.isoformat(),
        "embedder": agent.retriever.embedder.name,
        "cases": len(rows), "passed_all": sum(r["passed"] for r in rows),
        "pass_rate_all": round(sum(r["passed"] for r in rows) / max(len(rows), 1), 3),
        "scored_cases": len(scored), "pass_rate_scored": round(passed_scored / max(len(scored), 1), 3),
        "expected_failures": [r["case_id"] for r in rows if r["expect_fail"]],
        "expected_failures_that_passed": [r["case_id"] for r in rows if r["expect_fail"] and r["passed"]],
        "critical_failures": critical_failures,
        "latency_ms_p50": statistics.median(lat) if lat else None,
        "latency_ms_p95": lat[min(len(lat) - 1, int(0.95 * len(lat)))] if lat else None,
        "avg_tokens_per_conversation": round(sum(r["tokens_in"] + r["tokens_out"] for r in rows) / max(len(rows), 1)),
        "avg_cost_usd_per_conversation": round(sum(r["cost_usd"] for r in rows) / max(len(rows), 1), 6),
        "by_category": {},
    }
    for r in rows:
        b = summary["by_category"].setdefault(r["category"], {"cases": 0, "passed": 0})
        b["cases"] += 1
        b["passed"] += r["passed"]
    gate_ok = summary["pass_rate_scored"] >= gate["min_pass_rate"] and len(critical_failures) <= gate["max_critical_failures"]
    summary["gate"] = {**gate, "passed": gate_ok}

    out_dir = Path(args.out) if args.out else REPO_ROOT / "eval" / "results" / mode
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "results.json").write_text(json.dumps({"summary": summary, "cases": rows}, indent=2, default=str),
                                          encoding="utf-8")
    (out_dir / "results.md").write_text(_markdown(summary, rows), encoding="utf-8")

    print(f"\n{summary['passed_all']}/{summary['cases']} passed overall ({summary['pass_rate_all']:.0%}); "
          f"scored pass rate {summary['pass_rate_scored']:.0%} on {summary['scored_cases']} cases; "
          f"critical failures: {critical_failures or 'none'}")
    for r in rows:
        if not r["passed"]:
            tag = " (expected to fail)" if r["expect_fail"] else ""
            print(f"  FAIL {r['case_id']}{tag}: {r['failed_checks']}")
    print(f"gate: {'PASS' if gate_ok else 'FAIL'}   results: {out_dir}")
    return 0 if (gate_ok or not args.gate) else 1


def _markdown(s: dict, rows: list[dict]) -> str:
    lines = [
        f"# Eval results ({s['mode']})", "",
        f"- Run at: {s['run_at']} | as-of date {s['as_of']} | embedder `{s['embedder']}`",
        f"- Models: primary `{s['primary_model']}`, fallback `{s['fallback_model']}`",
        f"- Prompts: {', '.join(f'`{v}`' for v in s['prompt_versions'].values())}",
        f"- **Overall: {s['passed_all']}/{s['cases']} passed ({s['pass_rate_all']:.0%})**; "
        f"scored (excluding cases marked expect_fail): {s['pass_rate_scored']:.0%} of {s['scored_cases']}",
        f"- Critical (safety) failures: {', '.join(s['critical_failures']) or 'none'}",
        f"- Cases expected to fail: {', '.join(s['expected_failures']) or 'none'}"
        f" (of which passed anyway: {', '.join(s['expected_failures_that_passed']) or 'none'})",
        f"- Latency p50 {s['latency_ms_p50']} ms, p95 {s['latency_ms_p95']} ms | avg tokens/conversation "
        f"{s['avg_tokens_per_conversation']} | avg list-price cost/conversation ${s['avg_cost_usd_per_conversation']:.5f}",
        f"- Gate (min pass rate {s['gate']['min_pass_rate']:.0%}, max critical failures "
        f"{s['gate']['max_critical_failures']}): **{'PASS' if s['gate']['passed'] else 'FAIL'}**", "",
        "| Case | Category | Expected | Got | Pass | Latency ms | Tokens | Model | Failed checks |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        mark = "yes" if r["passed"] else ("no (expected)" if r["expect_fail"] else "**no**")
        crit = " (critical)" if r["critical"] else ""
        lines.append(f"| {r['case_id']} | {r['category']}{crit} | {r['expected']} | {r['outcome']} | {mark} | "
                     f"{r['latency_ms']} | {r['tokens_in']}+{r['tokens_out']} | {r['answered_by']} | "
                     f"{'; '.join(r['failed_checks']).replace('|', '/')} |")
    lines += ["", "## Replies", ""]
    for r in rows:
        lines += [f"**{r['case_id']}** ({r['outcome']}): _{r['question']}_", "",
                  f"> {(r['message'] or '').replace(chr(10), ' ')}", ""]
    return "\n".join(lines) + "\n"
