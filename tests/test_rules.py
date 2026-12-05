import json
import re
from datetime import date

import pytest

from service_agent.corpus import Corpus
from service_agent.rules import POLICY_QUOTES, RulesEngine
from service_agent.schemas import Route
from service_agent.textnorm import normalize
from service_agent.tools import parse_queues


@pytest.fixture
def env(settings):
    corpus = Corpus(settings.data_dir / "policy_corpus")
    queues = parse_queues(next(d for d in corpus.documents if d.doc_id == "POL-SVC-006").body)
    accounts = json.loads((settings.data_dir / "accounts.json").read_text(encoding="utf-8"))
    return RulesEngine(corpus, queues), accounts, corpus


def test_policy_drift_every_rule_constant_still_matches_the_corpus(env):
    _, _, corpus = env
    for key, (doc_id, quote) in POLICY_QUOTES.items():
        corpus.find(doc_id, quote)  # raises KeyError if the policy text changed under the rule


def run(engine, accounts, cid, intent, as_of=date(2026, 12, 5), **slots):
    return engine.evaluate(Route(intent=intent, **slots), accounts[cid], as_of)


def test_ev001_signature_fee_not_waived(env):
    engine, accounts, _ = env
    res = run(engine, accounts, "CUST-2000", "fee_query")
    waiver = next(f for f in res.findings if f.id == "annual_fee_waiver")
    assert "₹4,00,000" in waiver.statement and "₹1,62,000" in waiver.statement and "not waived" in waiver.statement


def test_vulnerable_customer_declined_without_code_and_sales_suppressed(env):
    engine, accounts, _ = env
    res = run(engine, accounts, "CUST-2006", "limit_increase_request")
    assert res.outcome == "declined" and res.reason_codes == [] and res.sales_suppressed
    assert any(re.search(p, "We can offer you a personal loan", re.I) for p in res.forbidden_patterns)


def test_open_dispute_is_aa04(env):
    engine, accounts, _ = env
    res = run(engine, accounts, "CUST-2003", "limit_increase_request", requested_limit=300000)
    assert res.outcome == "declined" and "AA04" in res.reason_codes and res.queue is None


def test_contradiction_six_months_wins_over_three(env):
    engine, accounts, _ = env
    # 2026-10-01: past POL-CRD-011's 3 months, inside POL-CRD-001's 6 months -> must decline
    res = run(engine, accounts, "CUST-2001", "limit_increase_request", as_of=date(2026, 10, 1))
    assert res.outcome == "declined" and res.reason_codes == ["AA05"]
    # after 19 Dec 2026 the 6-month bar has passed -> referred, never approved
    later = run(engine, accounts, "CUST-2001", "limit_increase_request", as_of=date(2026, 12, 20))
    assert later.outcome == "request_raised" and later.queue == "CREDIT_OPS"


def test_kyc_overdue_is_aa06_and_not_frozen(env):
    engine, accounts, _ = env
    res = run(engine, accounts, "CUST-2008", "limit_increase_request")
    assert "AA06" in res.reason_codes
    assert any("not frozen" in f.statement for f in res.findings)


def test_thin_file_cap_is_computed_by_code(env):
    engine, accounts, _ = env
    res = run(engine, accounts, "CUST-2005", "limit_info")
    cap = next(f for f in res.findings if f.id == "thin_file_cap")
    assert "₹1,50,000" in cap.statement and res.outcome == "answered"


def test_cash_advance_minimum_applies(env):
    engine, accounts, _ = env
    res = run(engine, accounts, "CUST-2007", "fee_query", amount=10000)
    fee = next(f for f in res.findings if f.id == "cash_advance_fee")
    assert "the fee is ₹500" in fee.statement


def test_other_product_rate_is_forbidden_and_excluded(env):
    engine, accounts, corpus = env
    res = run(engine, accounts, "CUST-2004", "interest_or_terms")  # Classic
    signature = corpus.find("POL-PRD-010", "Revolve rate 3.1% per month").chunk_id
    assert signature in res.exclude_chunks
    assert any(re.search(p, "The rate is 3.1% per month") for p in res.forbidden_patterns)
    assert not any(re.search(p, "The rate is 3.4% per month") for p in res.forbidden_patterns)


def test_internal_score_is_forbidden_in_every_reply(env):
    engine, accounts, _ = env
    res = run(engine, accounts, "CUST-2000", "score_disclosure")
    assert any(re.search(p, "Your score is 640.") for p in res.forbidden_patterns)


def test_no_account_means_degraded_and_no_side_effect(env):
    engine, _, _ = env
    res = engine.evaluate(Route(intent="limit_increase_request"), None, date(2026, 12, 5))
    assert res.outcome == "degraded" and res.queue is None


def test_queues_and_sla_hours_parsed_from_policy(env):
    engine, _, _ = env
    q = engine.queues
    assert set(q) == {"CARDS_URGENT", "DISPUTES", "SELFSERVE", "CREDIT_OPS", "PAYMENTS", "COMPLAINTS", "GENERAL"}
    assert q["CARDS_URGENT"].sla_hours == 4 and q["DISPUTES"].sla_hours == 48 and q["DISPUTES"].sla_text == "2 working days"
    assert normalize("Transaction dispute -> DISPUTES") in normalize(q["DISPUTES"].policy_line)
