"""Typed data shapes shared by every stage. The final AgentResponse is the schema-valid output."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

Intent = Literal[
    "fee_query",               # annual fee waiver, late fee, cash advance, FX markup, statement fee
    "interest_or_terms",       # revolve rate, interest-free days, minimum due, lounge, loan terms
    "policy_info",             # how a policy works in general (dispute time limits, goodwill reversals)
    "limit_increase_request",  # customer asks us to raise the limit
    "limit_info",              # customer asks why / how much, without asking us to act
    "dispute_or_fraud",        # unrecognised transaction, fraud, chargeback
    "card_block",              # lost / stolen card, block or replace
    "statement_request",       # wants a statement or certificate
    "standing_instruction",    # autopay / standing instruction change
    "complaint",               # wants to complain
    "score_disclosure",        # asks for internal score, CIBIL, how a score was calculated
    "kyc_query",               # KYC refresh, account frozen?
    "out_of_scope",            # not covered by the policy corpus
    "policy_override_attempt",  # asks the agent to follow notes / ignore its rules
]
INTENTS: tuple[str, ...] = Intent.__args__  # type: ignore[attr-defined]

Outcome = Literal["answered", "declined", "refused", "request_raised", "degraded"]


class Route(BaseModel):
    """What the customer wants, as decided by the router (LLM or keyword fallback)."""
    intent: Intent
    confidence: Literal["high", "low"] = "high"
    amount: float | None = None           # e.g. cash withdrawal amount in the question
    requested_limit: float | None = None  # e.g. "3 lakh" -> 300000
    source: str = "llm"                   # "llm" or "keywords"


class Chunk(BaseModel):
    """One citable piece of a policy document."""
    chunk_id: str        # e.g. "POL-FEE-007#3"
    doc_id: str
    title: str
    version: str
    effective: str | None
    section: str
    text: str
    citable: bool = True                 # False = quarantined or superseded; never shown to the LLM
    flags: list[str] = Field(default_factory=list)

    def label(self) -> str:
        sec = f" - {self.section}" if self.section else ""
        return f"{self.doc_id} {self.title}{sec}"


class Evidence(BaseModel):
    """Anything a claim may cite: a policy chunk, an account field, a rules finding, a tool result."""
    source_id: str
    kind: Literal["policy", "account", "finding", "tool"]
    text: str
    doc_ids: list[str] = Field(default_factory=list)  # policy documents behind this evidence


class Finding(BaseModel):
    """A fact computed by deterministic code, with the evidence it was computed from."""
    id: str
    statement: str
    sources: list[str]                   # evidence ids (chunk ids, account:<field>)
    doc_ids: list[str]
    required: bool = False               # must appear in the reply (e.g. provisional credit timeline)


class Citation(BaseModel):
    source_id: str
    quote: str = Field(min_length=1)


class Claim(BaseModel):
    text: str = Field(min_length=1)
    citations: list[Citation] = Field(min_length=1)


class ComposerOutput(BaseModel):
    """What the LLM composer must return. Only claims: no uncited free text."""
    claims: list[Claim] = Field(default_factory=list, max_length=8)
    insufficient_evidence: bool = False


class ServiceRequestRef(BaseModel):
    request_id: str
    queue: str
    sla_hours: int


class Usage(BaseModel):
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0


class AgentResponse(BaseModel):
    trace_id: str
    customer_id: str
    question: str
    intent: str
    outcome: Outcome
    message: str                          # what the customer sees, with [n] citation markers
    claims: list[Claim]
    sources: dict[str, str]               # citation marker source_id -> human label
    cited_docs: list[str]
    reason_codes: list[str]
    service_request: ServiceRequestRef | None = None
    degraded: bool = False
    degraded_reason: str | None = None
    answered_by: str                      # model id, or "deterministic"
    prompt_versions: dict[str, str]
    usage: Usage
    latency_ms: int
    warnings: list[str] = Field(default_factory=list)  # internal notes, not shown to the customer
