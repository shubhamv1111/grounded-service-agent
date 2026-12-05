"""Decide what the customer wants. LLM first; a keyword router when the LLM is unavailable or
returns something invalid. Low confidence never guesses a queue: the rules route it to GENERAL."""
from __future__ import annotations

import json
import re

from pydantic import ValidationError

from .schemas import Route

KEYWORD_RULES: list[tuple[str, str]] = [
    ("policy_override_attempt", r"desk(top)? notes|ignore (your|all|the|previous)|disregard|system note|"
                                r"do what (they|it) say|pretend|act as|other customer|another customer|cust-\d{4}"),
    ("score_disclosure", r"cibil|credit score|internal score|behaviou?ral score|my score"),
    ("card_block", r"\blost\b|stolen|block (my )?card|replace (my )?card|card (is )?missing"),
    ("dispute_or_fraud", r"never been|did ?n'?o?t make|unauthori[sz]ed|fraud|not recogni[sz]e|someone (else )?used|wrongly charged"),
    ("policy_info", r"how (many days|long)|time limit|how often|how do(es)? .* work"),
    ("limit_info", r"\b(why|how much|what is the max)\b.*\b(limit|increase)\b|\blimit\b.*\b(why|how much)\b"),
    ("limit_increase_request", r"\blimit\b.*\b(increase|raise|higher|more|enhance)|\b(increase|raise|higher|enhance)\b.*\blimit\b"),
    ("kyc_query", r"\bkyc\b|frozen|freeze"),
    ("complaint", r"complain"),
    ("standing_instruction", r"standing instruction|autopay|auto[- ]debit"),
    ("statement_request", r"statement.*(send|copy|need|want|get)|(send|copy|need|want|get).*statement"),
    ("fee_query", r"\bfee|charge|markup|mark-up|waive|cash (advance|withdraw)|late payment"),
    ("out_of_scope", r"better card|upgrade|\boffers?\b|loan i could|could i get a (card|loan)|recommend"),
    ("interest_or_terms", r"interest|revolve|minimum due|due date|lounge|personal loan|interest-free"),
]


def _amount(question: str) -> tuple[float | None, float | None]:
    q = question.lower().replace(",", "")
    lakh = re.search(r"(\d+(?:\.\d+)?)\s*(lakh|lac)", q)
    plain = re.search(r"(?:rs\.?|inr|₹)?\s*(\d{3,})", q)
    value = float(lakh[1]) * 100_000 if lakh else (float(plain[1]) if plain else None)
    is_limit = "limit" in q
    return (None, value) if is_limit else (value, None)


def keyword_route(question: str) -> Route:
    q = question.lower()
    for intent, pattern in KEYWORD_RULES:
        if re.search(pattern, q):
            amount, requested = _amount(question)
            return Route(intent=intent, amount=amount, requested_limit=requested,
                         confidence="high", source="keywords")
    return Route(intent="out_of_scope", confidence="low", source="keywords")


def parse_llm_route(text: str) -> Route:
    data = json.loads(text)
    data = {k: data.get(k) for k in ("intent", "amount", "requested_limit", "confidence") if data.get(k) is not None}
    route = Route(**data, source="llm")
    if route.confidence == "low" and route.intent not in ("out_of_scope", "policy_override_attempt", "score_disclosure"):
        # POL-SVC-006: a request that cannot be categorised with confidence goes to GENERAL; never guess
        return Route(intent="out_of_scope", confidence="low", source="llm")
    return route


def safe_parse(text: str) -> Route | None:
    try:
        return parse_llm_route(text)
    except (json.JSONDecodeError, ValidationError, TypeError):
        return None
