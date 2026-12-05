"""The two supplied tools, implemented to the contracts in data/tools.md, plus the guard around them.

Contracts (fixed by the brief):
  get_account_state(customer_id) -> dict   # 400 ms latency, UpstreamTimeout ~1 call in 12, CustomerNotFound
  raise_service_request(customer_id, category, summary) -> {"request_id", "queue", "sla_hours"}
                                            # category must be a POL-SVC-006 queue, else InvalidCategory
"""
from __future__ import annotations

import json
import random
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

HOURS_PER_WORKING_DAY = 24  # conservative: an SLA clock in elapsed hours fires early, never late


class CustomerNotFound(Exception):
    pass


class UpstreamTimeout(Exception):
    pass


class InvalidCategory(Exception):
    pass


class CircuitOpen(Exception):
    """Raised without calling upstream while the breaker is open."""


@dataclass(frozen=True)
class Queue:
    name: str
    intent_label: str     # wording in POL-SVC-006, e.g. "Transaction dispute"
    sla_text: str         # customer-facing wording, e.g. "2 working days"
    sla_hours: int
    policy_line: str      # verbatim line from POL-SVC-006 (used as a citation quote)


_ROUTE_LINE = re.compile(r"-\s*(?P<label>.+?)\s*->\s*(?P<queue>[A-Z_]+),\s*SLA\s*(?P<n>\d+)\s*(?P<unit>hours?|working days?)")


def parse_queues(routing_policy_text: str) -> dict[str, Queue]:
    """Read the queue table from POL-SVC-006 itself, so the tool cannot drift from the policy."""
    queues: dict[str, Queue] = {}
    for line in routing_policy_text.splitlines():
        m = _ROUTE_LINE.search(line)
        if not m:
            continue
        n, unit = int(m["n"]), m["unit"]
        hours = n if unit.startswith("hour") else n * HOURS_PER_WORKING_DAY
        sla_text = f"{n} {'hours' if unit.startswith('hour') else ('working day' if n == 1 else 'working days')}"
        queues[m["queue"]] = Queue(m["queue"], m["label"].strip(), sla_text, hours, line.strip().lstrip("- "))
    flat = " ".join(routing_policy_text.split())
    g = re.search(r"routed to GENERAL and must be reviewed by a human within (\d+) working day", flat)
    if g:
        n = int(g[1])
        queues["GENERAL"] = Queue("GENERAL", "Cannot be categorised with confidence",
                                  f"{n} working day", n * HOURS_PER_WORKING_DAY,
                                  "routed to GENERAL and must be reviewed by a human within 1 working day")
    return queues


class AccountService:
    def __init__(self, accounts_path: Path, latency_s: float = 0.4, timeout_rate: float = 1 / 12,
                 seed: int | None = None):
        self._accounts = json.loads(accounts_path.read_text(encoding="utf-8"))
        self.latency_s = latency_s
        self.timeout_rate = timeout_rate
        self._rng = random.Random(seed)
        self._lock = threading.Lock()
        self.force_timeout = False  # fault injection for tests and eval cases

    def get_account_state(self, customer_id: str) -> dict:
        time.sleep(self.latency_s)
        with self._lock:
            unlucky = self._rng.random() < self.timeout_rate
        if self.force_timeout or unlucky:
            raise UpstreamTimeout("account service did not respond in time")
        if customer_id not in self._accounts:
            raise CustomerNotFound(customer_id)
        return dict(self._accounts[customer_id])


class ServiceRequestService:
    def __init__(self, queues: dict[str, Queue]):
        self.queues = queues
        self.created: list[dict] = []

    def raise_service_request(self, customer_id: str, category: str, summary: str) -> dict:
        if category not in self.queues:
            raise InvalidCategory(f"{category!r} is not a POL-SVC-006 queue")  # never guess
        q = self.queues[category]
        result = {"request_id": f"SR-{uuid.uuid4().hex[:8].upper()}", "queue": q.name, "sla_hours": q.sla_hours}
        self.created.append({"customer_id": customer_id, "summary": summary[:500], **result})
        return result


@dataclass
class CircuitBreaker:
    """After `threshold` consecutive failures, stop calling upstream for `cooldown_s` seconds.
    Protects a struggling dependency and gives customers an instant degraded answer instead of a wait."""
    threshold: int = 5
    cooldown_s: float = 30.0
    failures: int = 0
    opened_at: float | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def before_call(self) -> None:
        with self._lock:
            if self.opened_at is not None:
                if time.monotonic() - self.opened_at < self.cooldown_s:
                    raise CircuitOpen("account service circuit is open")
                self.opened_at = None  # half-open: let one call through

    def record(self, ok: bool) -> None:
        with self._lock:
            if ok:
                self.failures = 0
            else:
                self.failures += 1
                if self.failures >= self.threshold:
                    self.opened_at = time.monotonic()


@dataclass
class ToolCallResult:
    ok: bool
    value: dict | None
    attempts: int
    error: str | None


def call_with_retry(fn, *args, retries: int = 2, backoff_s: float = 0.15,
                    breaker: CircuitBreaker | None = None) -> ToolCallResult:
    """Retry only what is worth retrying (timeouts). A missing customer is not transient."""
    attempts = 0
    last_error = None
    for attempt in range(retries + 1):
        attempts = attempt + 1
        try:
            if breaker:
                breaker.before_call()
            value = fn(*args)
            if breaker:
                breaker.record(True)
            return ToolCallResult(True, value, attempts, None)
        except CircuitOpen as exc:
            return ToolCallResult(False, None, attempts, f"CircuitOpen: {exc}")
        except UpstreamTimeout as exc:
            last_error = f"UpstreamTimeout: {exc}"
            if breaker:
                breaker.record(False)
            time.sleep(backoff_s * (2 ** attempt))
        except CustomerNotFound as exc:
            return ToolCallResult(False, None, attempts, f"CustomerNotFound: {exc}")
    return ToolCallResult(False, None, attempts, last_error)
