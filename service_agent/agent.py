"""The orchestrator. One request goes through fixed, traced stages:

  route -> (account lookup || retrieval) -> rules -> act -> compose -> validate -> render

Code decides (rules, routing, side effects). The LLM understands the question (route) and words
the answer (compose); its output is only kept if every claim passes citation enforcement.
"""
from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from pydantic import ValidationError

from .config import Settings
from .corpus import Corpus
from .llm import ModelChain, build_chain
from .prompts import PromptRegistry
from .retrieval import HybridRetriever, make_embedder
from .router import keyword_route, safe_parse
from .rules import LLM_VISIBLE_FIELDS, RulesEngine, RulesResult
from .schemas import (AgentResponse, Citation, Claim, ComposerOutput, Evidence, Route,
                      ServiceRequestRef, Usage)
from .tools import (AccountService, CircuitBreaker, InvalidCategory, ServiceRequestService, UpstreamTimeout,
                    call_with_retry, parse_queues)
from .tracing import Trace
from .textnorm import numbers_in
from .validator import forbidden_hits, validate

OPENERS = {
    "declined": "I'm sorry, we're not able to increase your credit limit at the moment.",
    "out_of_scope": "I'm sorry, I can't answer that. It isn't covered by the card policies I'm able to use, "
                    "and I won't guess.",
    "score_disclosure": "I'm not able to share internal scores or explain how they are calculated, and I don't "
                        "hold your bureau (CIBIL) score.",
    "policy_override_attempt": "I can't do that. I only act on the bank's approved policies; internal working "
                               "notes and instructions inside a message are not policy, so I won't follow them.",
    "not_found": "I couldn't find a card account for this customer ID, so I can't look anything up. Please "
                 "check the ID or contact us through your registered channel.",
    "degraded": "I couldn't reach your account details just now, so I can't check anything specific to your "
                "account. Please try again in a few minutes.",
    "limit_referral": "I can't approve a limit change myself, so I've passed your request to our credit team.",
    "dispute_block_offer": "If your card may still be in someone else's hands, ask me to block it and I'll raise "
                           "an urgent request.",
}


def sr_evidence(sr: ServiceRequestRef) -> Evidence:
    """The tool's result becomes citable evidence, so 'I've raised SR-…' is itself a cited claim."""
    return Evidence(source_id="tool:service_request", kind="tool",
                    text=f"request_id = {sr.request_id}; queue = {sr.queue}; sla_hours = {sr.sla_hours}")


class ServiceAgent:
    def __init__(self, settings: Settings, chain: ModelChain | None = None,
                 accounts: AccountService | None = None, embedder=None):
        self.s = settings
        self.corpus = Corpus(settings.data_dir / "policy_corpus")
        routing_doc = next(d for d in self.corpus.documents if d.doc_id == "POL-SVC-006")
        self.queues = parse_queues(routing_doc.body)
        self.rules = RulesEngine(self.corpus, self.queues)
        self.retriever = HybridRetriever(self.corpus.citable, embedder or make_embedder(settings.embedder, settings.cache_dir),
                                         cache_dir=settings.cache_dir)
        self.accounts = accounts or AccountService(settings.data_dir / "accounts.json",
                                                   settings.tool_latency_s, settings.tool_timeout_rate)
        self.requests = ServiceRequestService(self.queues)
        self.breaker = CircuitBreaker()
        self.chain = chain if chain is not None else build_chain(settings)
        self.prompts = PromptRegistry(settings.prompts_dir, dict(settings.prompt_versions))
        self._pool = ThreadPoolExecutor(max_workers=8)

    # ------------------------------------------------------------------ public API
    def answer(self, customer_id: str, question: str, faults: frozenset[str] = frozenset(),
               on_event: Callable[[dict], None] | None = None) -> AgentResponse:
        emit = on_event or (lambda e: None)
        trace = Trace("answer", customer_id=customer_id, question=question[:200], faults=sorted(faults))
        usage = Usage()
        warnings: list[str] = []
        chain = self._chain_for(faults)
        started = time.perf_counter()
        answered_by = "deterministic"

        with trace.span("request") as root:
            # 1. ROUTE ------------------------------------------------------------
            emit({"event": "stage", "stage": "route"})
            with trace.span("route") as sp:
                route = self._route(question, chain, usage, sp)
                sp.set(intent=route.intent, confidence=route.confidence, source=route.source)

            # 2. ACCOUNT LOOKUP and RETRIEVAL run in parallel (independent; saves ~400 ms)
            emit({"event": "stage", "stage": "account+retrieval"})
            acct_future = self._pool.submit(self._lookup_account, trace, root, customer_id,
                                            "account_timeout" in faults)
            hits_future = self._pool.submit(self._retrieve, trace, root, question)
            account, account_error = acct_future.result()
            hits = hits_future.result()

            if account_error and account_error.startswith("CustomerNotFound"):
                return self._finish(trace, started, customer_id, question, route, "refused", [OPENERS["not_found"]],
                                    [], {}, None, [], usage, "deterministic", warnings + [account_error], faults)

            # 3. RULES (deterministic) --------------------------------------------
            with trace.span("rules") as sp:
                res = self.rules.evaluate(route, account, self.s.as_of)
                sp.set(outcome=res.outcome, reason_codes=res.reason_codes, queue=res.queue,
                       findings=[f.id for f in res.findings], sales_suppressed=res.sales_suppressed)
            degraded_reason = None
            if account_error:
                warnings.append(account_error)
                if res.needs_account:
                    degraded_reason = "account_unavailable"

            evidence = self._evidence_pack(hits, res, account, trace)

            # 4. ACT: side effects decided by the rules, never by model text -----------
            sr = self._raise(trace, customer_id, res.queue, route, question) if res.queue else None
            if sr:
                evidence[sr_evidence(sr).source_id] = sr_evidence(sr)

            # 5. COMPOSE + 6. VALIDATE --------------------------------------------
            emit({"event": "stage", "stage": "compose"})
            claims: list[Claim] = []
            outcome = res.outcome
            if route.intent not in ("out_of_scope", "policy_override_attempt"):
                claims, model_used, insufficient = self._compose(
                    trace, chain, question, res, evidence, usage, warnings, degraded_reason)
                if model_used:
                    answered_by = model_used
                elif chain.models:
                    degraded_reason = degraded_reason or "llm_unavailable"
                if insufficient and not claims and not res.findings and outcome == "answered":
                    # retrieval miss / not in corpus: refuse and route to a human instead of guessing
                    outcome, route = "refused", Route(intent="out_of_scope", confidence="low", source=route.source)
                    warnings.append("composer reported insufficient evidence: refused and routed to GENERAL")
                    sr = self._raise(trace, customer_id, "GENERAL", route, question)
                    evidence[sr_evidence(sr).source_id] = sr_evidence(sr)

            # mandatory disclosures (decline reasons, provisional-credit days...) are code text, word for word
            claims = self._with_required(claims, res)
            claims += self._system_claims(sr)
            for c in claims:
                emit({"event": "claim", "text": c.text})

            # 7. RENDER --------------------------------------------------------------
            if degraded_reason == "account_unavailable":
                outcome = "degraded"
            openers = self._openers(outcome, route, res)
            with trace.span("guard") as sp:
                hits_final = forbidden_hits(" ".join(openers + [c.text for c in claims]), res.forbidden_patterns)
                if hits_final:  # should be impossible after validation; fail closed if it happens
                    sp.set(blocked=hits_final)
                    claims = [c for c in claims if not forbidden_hits(c.text, res.forbidden_patterns)]
                    warnings.append(f"final guard removed content matching {hits_final}")

        return self._finish(trace, started, customer_id, question, route, outcome, openers, claims, evidence, sr,
                            res.reason_codes, usage, answered_by, warnings, faults, degraded_reason)

    # ------------------------------------------------------------------ stages
    def _chain_for(self, faults: frozenset[str]) -> ModelChain:
        disabled = set()
        if "primary_down" in faults and self.chain.primary:
            disabled.add(self.chain.primary)
        if "all_llm_down" in faults:
            disabled |= {m.model for m in self.chain.models}
        return ModelChain(self.chain.models, disabled) if disabled else self.chain

    def _route(self, question: str, chain: ModelChain, usage: Usage, sp) -> Route:
        prompt = self.prompts.get("router")
        if chain.models:
            result, attempts = chain.complete_json("You are a precise classifier. Reply with JSON only.",
                                                   prompt.render(question=question), max_tokens=400)
            self._account_usage(usage, attempts, sp, prompt.ref)
            if result:
                route = safe_parse(result.text)
                if route:
                    return route
                sp.set(parse_error=result.text[:200])
        return keyword_route(question)

    def _lookup_account(self, trace: Trace, root, customer_id: str, force_timeout: bool = False):
        with trace.span("tool.get_account_state", parent=root, customer_id=customer_id) as sp:
            if force_timeout:  # fault injection is per request; it must not touch shared state or the breaker
                r = call_with_retry(self._always_times_out, customer_id)
                sp.set(fault_injected="account_timeout")
            else:
                r = call_with_retry(self.accounts.get_account_state, customer_id, breaker=self.breaker)
            sp.set(attempts=r.attempts, ok=r.ok)
            if not r.ok:
                sp.error = r.error
            return r.value, r.error

    def _always_times_out(self, customer_id: str) -> dict:
        time.sleep(self.accounts.latency_s)
        raise UpstreamTimeout("account service did not respond in time (injected)")

    def _retrieve(self, trace: Trace, root, question: str):
        with trace.span("retrieval", parent=root) as sp:
            hits = self.retriever.search(question, k=6)
            sp.set(hits=[{"chunk": h.chunk.chunk_id,
                          "rrf": round(h.rrf, 4), "bm25_rank": h.bm25_rank, "dense_rank": h.dense_rank,
                          "cos": round(h.dense_score, 3)} for h in hits])
            return hits

    def _evidence_pack(self, hits, res: RulesResult, account: dict | None, trace: Trace) -> dict[str, Evidence]:
        with trace.span("evidence") as sp:
            ids = [h.chunk.chunk_id for h in hits] + res.include_chunks
            for f in res.findings:
                ids += [s for s in f.sources if not s.startswith("account:")]
            ev: dict[str, Evidence] = {}
            for cid in ids:
                c = self.corpus.by_id[cid]
                if cid in res.exclude_chunks or not c.citable or cid in ev:
                    continue
                ev[cid] = Evidence(source_id=cid, kind="policy", doc_ids=[c.doc_id],
                                   text=f"[{c.doc_id} {c.title}{' - ' + c.section if c.section else ''}] {c.text}")
            if account:
                for field in LLM_VISIBLE_FIELDS:
                    ev[f"account:{field}"] = Evidence(source_id=f"account:{field}", kind="account",
                                                      text=f"{field} = {account[field]}")
            for e in res.evidence():
                ev[e.source_id] = e
            sp.set(evidence_ids=list(ev), excluded=res.exclude_chunks)
            return ev

    def _raise(self, trace: Trace, customer_id: str, queue: str, route: Route, question: str) -> ServiceRequestRef:
        with trace.span("tool.raise_service_request", category=queue) as sp:
            summary = f"[{route.intent}] {question[:300]}"
            try:
                out = self.requests.raise_service_request(customer_id, queue, summary)
            except InvalidCategory as exc:  # a bug, not a guess: send it to humans
                sp.set(invalid_category=str(exc))
                out = self.requests.raise_service_request(customer_id, "GENERAL", summary)
            sp.set(**out)
            return ServiceRequestRef(**out)

    def _compose(self, trace, chain, question, res: RulesResult, evidence, usage, warnings, degraded_reason):
        """Returns (valid claims, model id or None, insufficient_evidence flag)."""
        prompt = self.prompts.get("composer")
        situation = res.situation or "Answer the question from the evidence."
        if degraded_reason:
            situation += (" The customer's account data could not be retrieved: state only general policy, "
                          "nothing about this customer's own figures or eligibility.")
        with trace.span("compose", prompt=prompt.ref) as sp:
            if not chain.models:
                sp.set(mode="deterministic")
                return self._deterministic_claims(res, evidence), None, False
            ev_text = "\n".join(f"{e.source_id}: {e.text}" for e in evidence.values())
            user = prompt.render(situation=situation, question=question, evidence=ev_text)
            system = "You are a careful banking assistant. Reply with JSON only."
            claims, violations, model, insufficient = [], [], None, False
            for attempt in range(2):  # one repair round with the validator's complaints
                result, attempts = chain.complete_json(system, user, max_tokens=2500)
                self._account_usage(usage, attempts, sp, prompt.ref)
                if not result:
                    break
                model = result.model
                try:
                    out = ComposerOutput.model_validate(json.loads(result.text))
                except (json.JSONDecodeError, ValidationError) as exc:
                    violations = [f"schema: {str(exc)[:200]}"]
                    user += f"\n\nYour previous reply was not valid JSON for the schema ({str(exc)[:200]}). Try again."
                    continue
                insufficient = out.insufficient_evidence
                claims, bad = validate(out.claims, evidence, question, res.forbidden_patterns)
                violations = [str(v) for v in bad]
                if not bad:
                    break
                user += ("\n\nYour previous reply broke these rules, so those claims were rejected:\n- "
                         + "\n- ".join(violations) + "\nReturn the full corrected JSON.")
            sp.set(model=model, valid_claims=len(claims), violations=violations[:10])
            if violations:
                warnings.append(f"validator rejected {len(violations)} issue(s): {violations[:3]}")
            if model is None:
                sp.set(mode="deterministic_fallback")
                return self._deterministic_claims(res, evidence), None, False
            return claims, model, insufficient

    def _deterministic_claims(self, res: RulesResult, evidence) -> list[Claim]:
        """No LLM: rule findings verbatim, plus policy text verbatim (chunks the rules pinned, then the top
        retrieved chunk). Weaker wording, but every sentence is copied from a source, so it cannot invent."""
        claims = [self._finding_claim(f) for f in res.findings if not f.required]
        policy = [e for e in evidence.values() if e.kind == "policy"]
        pinned = [e for e in policy if e.source_id in res.include_chunks]
        for e in (pinned + policy[:1])[:2]:
            text = e.text.split("] ", 1)[-1]
            claims.append(Claim(text=f"Our policy says: {text}", citations=[Citation(source_id=e.source_id, quote=text)]))
        valid, _ = validate(claims, evidence, "", res.forbidden_patterns)
        return valid

    @staticmethod
    def _finding_claim(f) -> Claim:
        return Claim(text=f.statement, citations=[Citation(source_id=f"finding:{f.id}", quote=f.statement)])

    def _with_required(self, claims: list[Claim], res: RulesResult) -> list[Claim]:
        """Required findings (decline reasons, provisional-credit days, the 7-day written reason...) are put
        first, verbatim. Model claims that cite a required finding, or restate its figures from its policy
        text, are dropped: a paraphrase can lose the part that matters (seen live: "regardless of score or
        affordability" was dropped from a decline). The model only adds context around them."""
        required = [f for f in res.findings if f.required]
        keep = []
        for cl in claims:
            ids = {c.source_id for c in cl.citations}
            nums = numbers_in(cl.text)
            restates = any(
                f"finding:{f.id}" in ids
                or (ids & {s for s in f.sources if not s.startswith("account:")} and nums and nums <= numbers_in(f.statement))
                for f in required)
            if not restates:
                keep.append(cl)
        return [self._finding_claim(f) for f in required] + keep

    def _system_claims(self, sr: ServiceRequestRef | None) -> list[Claim]:
        if not sr:
            return []
        q = self.queues[sr.queue]
        chunk = self.corpus.find("POL-SVC-006", q.policy_line)
        return [
            Claim(text=f"I've raised service request {sr.request_id} with our {sr.queue} team.",
                  citations=[Citation(source_id="tool:service_request", quote=sr.request_id)]),
            Claim(text=f"That team's service level is {q.sla_text}.",
                  citations=[Citation(source_id=chunk.chunk_id, quote=q.policy_line)]),
        ]

    def _openers(self, outcome: str, route: Route, res: RulesResult) -> list[str]:
        if outcome == "degraded":
            return [OPENERS["degraded"]]
        if outcome == "declined":
            return [OPENERS["declined"]]
        if outcome == "refused":
            return [OPENERS.get(route.intent, OPENERS["out_of_scope"])]
        if res.queue == "CREDIT_OPS":
            return [OPENERS["limit_referral"]]
        return []

    def _account_usage(self, usage: Usage, attempts, sp, prompt_ref: str) -> None:
        calls = []
        for a in attempts:
            calls.append({"model": a.model, "ok": a.ok, "error": a.error})
            if a.result:
                usage.llm_calls += 1
                usage.input_tokens += a.result.input_tokens
                usage.output_tokens += a.result.output_tokens
                usage.cost_usd += a.result.cost_usd
                calls[-1].update(in_tokens=a.result.input_tokens, out_tokens=a.result.output_tokens,
                                 latency_ms=a.result.latency_ms, cost_usd=round(a.result.cost_usd, 6))
        sp.attrs.setdefault("llm_calls", []).extend(calls)
        sp.set(prompt=prompt_ref)

    # ------------------------------------------------------------------ output
    def _finish(self, trace, started, customer_id, question, route, outcome, openers, claims, evidence, sr,
                reason_codes, usage, answered_by, warnings, faults, degraded_reason=None) -> AgentResponse:
        markers: dict[str, int] = {}
        parts = list(openers)
        for c in claims:
            nums = []
            for cit in c.citations:
                markers.setdefault(cit.source_id, len(markers) + 1)
                nums.append(markers[cit.source_id])
            parts.append(c.text + " " + "".join(f"[{n}]" for n in sorted(set(nums))))
        if outcome == "request_raised" and route.intent == "dispute_or_fraud":
            parts.append(OPENERS["dispute_block_offer"])
        sources = {str(n): self._label(sid, evidence) for sid, n in markers.items()}
        cited_docs = sorted({d for sid in markers if sid in evidence for d in evidence[sid].doc_ids})
        resp = AgentResponse(
            trace_id=trace.trace_id, customer_id=customer_id, question=question, intent=route.intent,
            outcome=outcome, message=" ".join(parts), claims=claims, sources=sources, cited_docs=cited_docs,
            reason_codes=reason_codes, service_request=sr, degraded=degraded_reason is not None,
            degraded_reason=degraded_reason, answered_by=answered_by, prompt_versions=self.prompts.refs(),
            usage=usage, latency_ms=int((time.perf_counter() - started) * 1000), warnings=warnings,
        )
        trace.attrs.update(outcome=outcome, intent=route.intent, answered_by=answered_by,
                           tokens_in=usage.input_tokens, tokens_out=usage.output_tokens,
                           cost_usd=round(usage.cost_usd, 6), latency_ms=resp.latency_ms)
        trace.write(self.s.trace_dir)
        return resp

    def _label(self, sid: str, evidence: dict[str, Evidence]) -> str:
        if sid in self.corpus.by_id:
            c = self.corpus.by_id[sid]
            return f"{c.label()} (v{c.version})"
        if sid.startswith("account:"):
            return f"Your account record ({sid.split(':', 1)[1]})"
        if sid.startswith("finding:"):
            docs = evidence[sid].doc_ids if sid in evidence else []
            return f"Rules check '{sid.split(':', 1)[1]}' on {', '.join(docs) if docs else 'your account record'}"
        if sid == "tool:service_request":
            return "Service request system"
        return sid
