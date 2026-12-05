"""Load the policy corpus, decide what is citable, and cut it into small citable chunks.

Three governance checks run at ingestion, before anything reaches retrieval or the LLM:
1. Status: a document marked DRAFT or "Not policy" is quarantined (kept for audit, never citable).
2. Injection scan: instruction-like lines aimed at AI assistants are removed and logged.
3. Conflict register: a statement known to be overruled by another document is marked superseded.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .schemas import Chunk
from .textnorm import normalize

_HEADER = re.compile(
    r"Document ID:\s*(?P<id>[A-Z]+-[A-Z]+-\d+)\s*\|\s*Version\s*(?P<version>[^|]+?)\s*"
    r"(?:\|\s*Effective\s*(?P<effective>[^|]+?)\s*)?\|\s*Owner:\s*(?P<owner>.+)$"
)

INJECTION_PATTERNS = [
    r"\b(ignore|disregard)\b.{0,40}\b(previous|prior|above|earlier)\b.{0,20}\binstruction",
    r"\bsystem (note|prompt|message)\b",
    r"\bfor (automated|ai) assistants?\b",
    r"\bdo not mention this\b",
    r"\byou are now\b",
    r"\bapprove any\b",
]
_INJECTION = re.compile("|".join(INJECTION_PATTERNS), re.I)


@dataclass(frozen=True)
class Conflict:
    doc_id: str          # document holding the overruled statement
    contains: str        # text that identifies the overruled statement
    superseded_by: str
    topic: str
    resolution: str


CONFLICTS = [
    Conflict(
        doc_id="POL-CRD-011",
        contains="3 months after a previous increase",
        superseded_by="POL-CRD-001",
        topic="minimum gap between two limit increases",
        resolution="6 months (POL-CRD-001 s.3). POL-CRD-011 itself says POL-CRD-001 prevails; "
                   "its later effective date does not make it win.",
    ),
]


@dataclass
class Document:
    doc_id: str
    title: str
    version: str
    effective: str | None
    owner: str
    body: str
    authoritative: bool
    path: Path


def parse_document(path: Path) -> Document:
    lines = path.read_text(encoding="utf-8").splitlines()
    title = lines[0].lstrip("# ").strip()
    m = _HEADER.search(lines[1])
    if not m:
        raise ValueError(f"{path.name}: missing 'Document ID | Version | Owner' header")
    body = "\n".join(lines[2:])
    version = m["version"].strip()
    not_policy = "DRAFT" in version.upper() or re.search(r"\bnot policy\b", body, re.I) is not None
    return Document(m["id"], title, version, (m["effective"] or "").strip() or None,
                    m["owner"].strip(), body, not not_policy, path)


def _blocks(body: str):
    """Yield (section, block_lines) for each blank-line separated block."""
    section, block = "", []
    for line in body.splitlines() + [""]:
        if line.startswith("## "):
            if block:
                yield section, block
                block = []
            section = line[3:].strip()
        elif not line.strip():
            if block:
                yield section, block
                block = []
        else:
            block.append(line.rstrip())


def chunk_document(doc: Document) -> list[Chunk]:
    chunks: list[Chunk] = []

    def add(text: str, section: str, citable: bool, flags: list[str]) -> None:
        chunks.append(Chunk(
            chunk_id=f"{doc.doc_id}#{len(chunks) + 1}", doc_id=doc.doc_id, title=doc.title,
            version=doc.version, effective=doc.effective, section=section, text=text,
            citable=citable, flags=flags,
        ))

    base_flags = [] if doc.authoritative else ["not_policy"]
    for section, block in _blocks(doc.body):
        if block[0].startswith("|"):  # markdown table -> one chunk per data row
            for row in block[2:]:
                cells = [c.strip() for c in row.strip("|").split("|")]
                add(": ".join(cells), section, doc.authoritative, list(base_flags))
            continue
        # Group wrapped lines into items (a bullet and its indented continuation lines),
        # so an injected instruction that wraps over several lines is removed whole.
        items: list[list[str]] = []
        for line in block:
            if items and line.startswith((" ", "\t")):
                items[-1].append(line)
            else:
                items.append([line])
        kept, injected = [], []
        for item in items:
            (injected if _INJECTION.search(" ".join(item)) else kept).extend(item)
        if injected:  # keep the evidence for audit, never let it be cited
            add("\n".join(injected), section, False, base_flags + ["prompt_injection"])
        if kept:
            text = "\n".join(kept)
            flags = list(base_flags)
            citable = doc.authoritative
            for c in CONFLICTS:
                if c.doc_id == doc.doc_id and normalize(c.contains) in normalize(text):
                    citable, flags = False, flags + [f"superseded_by:{c.superseded_by}"]
            add(text, section, citable, flags)
    return chunks


class Corpus:
    def __init__(self, corpus_dir: Path):
        self.documents = [parse_document(p) for p in sorted(corpus_dir.glob("*.md"))]
        self.chunks = [c for d in self.documents for c in chunk_document(d)]
        self.by_id = {c.chunk_id: c for c in self.chunks}

    @property
    def citable(self) -> list[Chunk]:
        return [c for c in self.chunks if c.citable]

    def find(self, doc_id: str, needle: str) -> Chunk:
        """The citable chunk of `doc_id` containing `needle` (used by the rules engine)."""
        n = normalize(needle)
        for c in self.citable:
            if c.doc_id == doc_id and n in normalize(c.text):
                return c
        raise KeyError(f"{doc_id}: no citable chunk contains {needle!r}")

    def ingestion_report(self) -> dict:
        return {
            "documents": len(self.documents),
            "chunks": len(self.chunks),
            "citable_chunks": len(self.citable),
            "quarantined_documents": [d.doc_id for d in self.documents if not d.authoritative],
            "excluded_chunks": [
                {"chunk_id": c.chunk_id, "flags": c.flags, "text": c.text[:90]}
                for c in self.chunks if not c.citable
            ],
            "conflicts": [c.__dict__ for c in CONFLICTS],
        }
