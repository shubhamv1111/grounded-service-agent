"""Text normalisation used wherever we compare model output with source text."""
from __future__ import annotations

import re

_DIGIT_COMMA = re.compile(r"(?<=\d),(?=\d)")
_SPACES = re.compile(r"\s+")
# Identifiers whose digits are not "figures": POL-FEE-007, AA04, SR-1A2B3C, CUST-2000, s.3
_ID_TOKENS = re.compile(r"\b(?:POL-[A-Z]+-\d+|AA\d{2}|SR-[A-Z0-9]+|CUST-\d+|[A-Z]+-\d+)\b", re.I)
_NUMBER = re.compile(r"\d+(?:\.\d+)?")


def normalize(text: str) -> str:
    """Lower-case, unify quotes/dashes, drop thousands separators and currency marks, collapse spaces."""
    t = text.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    t = t.replace("–", "-").replace("—", "-").replace("₹", " ")
    t = _DIGIT_COMMA.sub("", t)
    t = re.sub(r"\brs\.?\s*(?=\d)", " ", t, flags=re.I)
    t = t.replace("*", "").replace("`", "")
    return _SPACES.sub(" ", t).strip().lower()


def numbers_in(text: str) -> set[str]:
    """Figures mentioned in a text (identifiers such as POL-FEE-007 or AA04 are ignored)."""
    cleaned = _ID_TOKENS.sub(" ", text)
    out = set()
    for n in _NUMBER.findall(normalize(cleaned)):
        out.add(n.rstrip("0").rstrip(".") if "." in n else n.lstrip("0") or "0")
    return out


def indian_format(n: float) -> str:
    """162000 -> '1,62,000' (Indian digit grouping, as the corpus writes amounts)."""
    whole = int(round(n))
    s = str(abs(whole))
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        s = ",".join(groups + [tail])
    return ("-" if whole < 0 else "") + s
