"""Minimal tracing: one trace per request, nested spans with latency, attributes, token usage and errors.
Written as JSON lines to traces/traces.jsonl. In production these spans would go to an
OpenTelemetry collector; the shape (trace_id, span_id, parent_id, attrs) maps onto it directly."""
from __future__ import annotations

import json
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


class Span:
    def __init__(self, name: str, parent_id: str | None, attrs: dict):
        self.name = name
        self.span_id = uuid.uuid4().hex[:8]
        self.parent_id = parent_id
        self.attrs = dict(attrs)
        self.start = time.perf_counter()
        self.end: float | None = None
        self.error: str | None = None

    def set(self, **attrs) -> None:
        self.attrs.update(attrs)

    def to_dict(self, t0: float) -> dict:
        return {
            "span_id": self.span_id, "parent_id": self.parent_id, "name": self.name,
            "start_ms": round((self.start - t0) * 1000, 1),
            "duration_ms": round(((self.end or time.perf_counter()) - self.start) * 1000, 1),
            "error": self.error, "attrs": self.attrs,
        }


class Trace:
    def __init__(self, name: str, **attrs):
        self.trace_id = uuid.uuid4().hex[:16]
        self.name = name
        self.attrs = attrs
        self.t0 = time.perf_counter()
        self.started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.spans: list[Span] = []
        self._local = threading.local()  # each thread keeps its own stack of open spans
        self._lock = threading.Lock()

    def _stack(self) -> list[Span]:
        if not hasattr(self._local, "stack"):
            self._local.stack = []
        return self._local.stack

    @contextmanager
    def span(self, name: str, parent: Span | None = None, **attrs):
        stack = self._stack()
        parent_id = parent.span_id if parent else (stack[-1].span_id if stack else None)
        s = Span(name, parent_id, attrs)
        with self._lock:
            self.spans.append(s)
        stack.append(s)
        try:
            yield s
        except Exception as exc:
            s.error = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            s.end = time.perf_counter()
            stack.pop()

    def to_dict(self) -> dict:
        return {"trace_id": self.trace_id, "name": self.name, "started_at": self.started_at,
                "attrs": self.attrs, "spans": [s.to_dict(self.t0) for s in self.spans]}

    def write(self, trace_dir: Path) -> None:
        trace_dir.mkdir(parents=True, exist_ok=True)
        with (trace_dir / "traces.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(self.to_dict(), default=str) + "\n")


def render_tree(trace: dict) -> str:
    """Pretty-print a trace dict as an indented tree."""
    lines = [f"trace {trace['trace_id']}  {trace['name']}  {trace['attrs']}"]
    children: dict[str | None, list[dict]] = {}
    for s in trace["spans"]:
        children.setdefault(s["parent_id"], []).append(s)

    def walk(parent: str | None, depth: int) -> None:
        for s in children.get(parent, []):
            keep = {k: v for k, v in s["attrs"].items() if k not in ("prompt_text",)}
            err = f"  ERROR={s['error']}" if s["error"] else ""
            lines.append(f"{'  ' * depth}- {s['name']:<16} {s['duration_ms']:>8.1f} ms  {json.dumps(keep, default=str)[:220]}{err}")
            walk(s["span_id"], depth + 1)

    walk(None, 1)
    return "\n".join(lines)
