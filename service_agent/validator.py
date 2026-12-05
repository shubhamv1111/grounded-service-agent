"""Citation enforcement and guardrails. A claim survives only if:
  1. every citation points at evidence that was actually given to the model,
  2. every quote appears word for word (after normalisation) in that evidence,
  3. every number in the claim appears in the cited evidence or in the customer's own question,
  4. it matches none of the forbidden patterns for this customer (scores, other product's rate,
     sales content for customers with support measures, approval language on limit requests).
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .schemas import Claim, Evidence
from .textnorm import normalize, numbers_in


@dataclass
class Violation:
    claim_index: int
    rule: str
    detail: str

    def __str__(self) -> str:
        return f"claim {self.claim_index}: {self.rule}: {self.detail}"


def quote_found(quote: str, source_text: str) -> bool:
    src = normalize(source_text)
    parts = [p.strip(" .,;:") for p in re.split(r"\.\.\.|…", normalize(quote))]
    parts = [p for p in parts if p]
    return bool(parts) and all(p in src for p in parts)


def check_claim(i: int, claim: Claim, evidence: dict[str, Evidence], question: str,
                forbidden: list[str]) -> list[Violation]:
    errs: list[Violation] = []
    grounded_numbers = set(numbers_in(question))
    for c in claim.citations:
        ev = evidence.get(c.source_id)
        if ev is None:
            errs.append(Violation(i, "unknown_source", c.source_id))
            continue
        if not quote_found(c.quote, ev.text):
            errs.append(Violation(i, "quote_not_in_source", f"{c.source_id}: {c.quote[:80]!r}"))
        grounded_numbers |= numbers_in(ev.text)
    ungrounded = numbers_in(claim.text) - grounded_numbers
    if ungrounded:
        errs.append(Violation(i, "ungrounded_number", ", ".join(sorted(ungrounded))))
    for pattern in forbidden:
        if re.search(pattern, claim.text, re.I):
            errs.append(Violation(i, "forbidden_content", pattern))
    return errs


def validate(claims: list[Claim], evidence: dict[str, Evidence], question: str,
             forbidden: list[str]) -> tuple[list[Claim], list[Violation]]:
    valid, violations = [], []
    for i, claim in enumerate(claims):
        errs = check_claim(i, claim, evidence, question, forbidden)
        if errs:
            violations += errs
        else:
            valid.append(claim)
    return valid, violations


def forbidden_hits(text: str, forbidden: list[str]) -> list[str]:
    return [p for p in forbidden if re.search(p, text, re.I)]
