from service_agent.schemas import Citation, Claim, Evidence
from service_agent.validator import quote_found, validate

EVIDENCE = {
    "POL-PRD-010#1": Evidence(source_id="POL-PRD-010#1", kind="policy",
                              text="[POL-PRD-010 Product Terms Summary - Classic Card] Revolve rate 3.4% per month."),
    "account:card_year_spend": Evidence(source_id="account:card_year_spend", kind="account",
                                        text="card_year_spend = 162000"),
}


def claim(text, sid, quote):
    return Claim(text=text, citations=[Citation(source_id=sid, quote=quote)])


def test_valid_claim_passes():
    ok, bad = validate([claim("Your revolve rate is 3.4% per month.", "POL-PRD-010#1", "Revolve rate 3.4% per month")],
                       EVIDENCE, "", [])
    assert len(ok) == 1 and not bad


def test_indian_number_format_matches_plain_digits():
    assert quote_found("1,62,000", "card_year_spend = 162000")


def test_invented_source_is_rejected():
    _, bad = validate([claim("Travel insurance is included.", "POL-INS-001#1", "insurance")], EVIDENCE, "", [])
    assert bad[0].rule == "unknown_source"


def test_paraphrased_quote_is_rejected():
    _, bad = validate([claim("The rate is 3.4%.", "POL-PRD-010#1", "interest of 3.4 percent")], EVIDENCE, "", [])
    assert any(v.rule == "quote_not_in_source" for v in bad)


def test_number_not_in_cited_evidence_is_rejected():
    # quoting the right sentence does not let the model state the other product's rate
    _, bad = validate([claim("Your rate is 3.1% per month.", "POL-PRD-010#1", "Revolve rate 3.4% per month")],
                      EVIDENCE, "", [])
    assert any(v.rule == "ungrounded_number" for v in bad)


def test_numbers_from_the_question_are_allowed():
    ok, _ = validate([claim("For a withdrawal of 10,000 the rate is 3.4% per month.", "POL-PRD-010#1", "3.4%")],
                     EVIDENCE, "I withdrew 10,000", [])
    assert ok


def test_forbidden_pattern_rejects_claim():
    _, bad = validate([claim("Your rate is 3.4% per month and your score is 640.", "POL-PRD-010#1", "3.4%")],
                      EVIDENCE, "", [r"(?<![\d.])640(?![\d.])"])
    assert any(v.rule in ("forbidden_content", "ungrounded_number") for v in bad)
