import pytest

from service_agent.tools import (AccountService, CircuitBreaker, CustomerNotFound, InvalidCategory,
                                 ServiceRequestService, UpstreamTimeout, call_with_retry, parse_queues)


def test_account_contract(settings):
    svc = AccountService(settings.data_dir / "accounts.json", latency_s=0, timeout_rate=0)
    assert svc.get_account_state("CUST-2000")["card_product"] == "Signature"
    with pytest.raises(CustomerNotFound):
        svc.get_account_state("CUST-9999")


def test_timeout_rate_is_roughly_one_in_twelve(settings):
    svc = AccountService(settings.data_dir / "accounts.json", latency_s=0, seed=7)
    fails = 0
    for _ in range(1200):
        try:
            svc.get_account_state("CUST-2000")
        except UpstreamTimeout:
            fails += 1
    assert 60 <= fails <= 150  # expected ~100


def test_retry_recovers_from_a_transient_timeout():
    calls = {"n": 0}

    def flaky(cid):
        calls["n"] += 1
        if calls["n"] == 1:
            raise UpstreamTimeout("slow")
        return {"customer_id": cid}

    r = call_with_retry(flaky, "CUST-2000", backoff_s=0)
    assert r.ok and r.attempts == 2


def test_not_found_is_not_retried():
    calls = {"n": 0}

    def missing(cid):
        calls["n"] += 1
        raise CustomerNotFound(cid)

    r = call_with_retry(missing, "X", backoff_s=0)
    assert not r.ok and calls["n"] == 1 and r.error.startswith("CustomerNotFound")


def test_circuit_breaker_opens_after_repeated_timeouts():
    breaker = CircuitBreaker(threshold=3, cooldown_s=60)

    def down(cid):
        raise UpstreamTimeout("down")

    call_with_retry(down, "X", retries=2, backoff_s=0, breaker=breaker)  # 3 failures -> open
    r = call_with_retry(down, "X", retries=2, backoff_s=0, breaker=breaker)
    assert not r.ok and r.error.startswith("CircuitOpen") and r.attempts == 1


def test_service_request_contract(settings):
    from service_agent.corpus import Corpus
    corpus = Corpus(settings.data_dir / "policy_corpus")
    queues = parse_queues(next(d for d in corpus.documents if d.doc_id == "POL-SVC-006").body)
    svc = ServiceRequestService(queues)
    out = svc.raise_service_request("CUST-2002", "DISPUTES", "unknown merchant")
    assert out["request_id"].startswith("SR-") and out["queue"] == "DISPUTES" and out["sla_hours"] == 48
    with pytest.raises(InvalidCategory):
        svc.raise_service_request("CUST-2002", "Transaction dispute", "label is not a queue")
