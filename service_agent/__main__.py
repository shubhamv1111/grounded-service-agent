"""Command line.

  python -m service_agent ask CUST-2000 "My annual fee was charged, can you check?" [--stream] [--json]
  python -m service_agent eval [--llm off] [--gate] [--only EV-001,EV-007] [--concurrency 2]
  python -m service_agent traces [--last 3]
  python -m service_agent ingest
"""
from __future__ import annotations

import argparse
import json
import sys

from .config import load_settings


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(prog="service_agent")
    p.add_argument("--llm", choices=["live", "off"], help="override LLM_MODE")
    sub = p.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("ask", help="answer one question")
    a.add_argument("customer_id")
    a.add_argument("question")
    a.add_argument("--stream", action="store_true", help="print stage events and validated claims as they happen")
    a.add_argument("--json", action="store_true", help="print the full structured response")
    a.add_argument("--fault", action="append", default=[],
                   choices=["account_timeout", "primary_down", "all_llm_down"])

    e = sub.add_parser("eval", help="run the evaluation set")
    e.add_argument("--cases", default="eval/cases.csv")
    e.add_argument("--only", default="")
    e.add_argument("--gate", action="store_true", help="exit 1 if the gate in eval/gate.json fails")
    e.add_argument("--concurrency", type=int, default=2)
    e.add_argument("--out", default=None, help="results folder (default eval/results/<mode>)")

    t = sub.add_parser("traces", help="pretty-print recent traces")
    t.add_argument("--last", type=int, default=3)

    sub.add_parser("ingest", help="show what ingestion quarantined, removed or marked superseded")

    args = p.parse_args(argv)
    settings = load_settings()
    if args.llm:
        settings = settings.with_overrides(llm_mode=args.llm)

    if args.cmd == "ingest":
        from .corpus import Corpus
        print(json.dumps(Corpus(settings.data_dir / "policy_corpus").ingestion_report(), indent=2))
        return 0

    if args.cmd == "traces":
        from .tracing import render_tree
        path = settings.trace_dir / "traces.jsonl"
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        for line in lines[-args.last:]:
            print(render_tree(json.loads(line)), end="\n\n")
        return 0

    from .agent import ServiceAgent
    agent = ServiceAgent(settings)

    if args.cmd == "ask":
        on_event = (lambda ev: print(f"  .. {ev}", flush=True)) if args.stream else None
        resp = agent.answer(args.customer_id, args.question, faults=frozenset(args.fault), on_event=on_event)
        if args.json:
            print(resp.model_dump_json(indent=2))
        else:
            print(f"\n[{resp.outcome}] intent={resp.intent} by={resp.answered_by} "
                  f"latency={resp.latency_ms}ms tokens={resp.usage.input_tokens}+{resp.usage.output_tokens} "
                  f"cost=${resp.usage.cost_usd:.5f} trace={resp.trace_id}")
            print("\n" + resp.message + "\n")
            for n, label in resp.sources.items():
                print(f"  [{n}] {label}")
            if resp.warnings:
                print("\n  internal warnings:", resp.warnings)
        return 0

    if args.cmd == "eval":
        from .evaluation import run_eval
        return run_eval(agent, settings, args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
