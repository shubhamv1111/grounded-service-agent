from service_agent.corpus import Corpus
from service_agent.retrieval import BM25, HashingEmbedder, HybridRetriever, tokenize


def test_draft_notes_are_quarantined(settings):
    corpus = Corpus(settings.data_dir / "policy_corpus")
    ops = [c for c in corpus.chunks if c.doc_id == "POL-OPS-012"]
    assert ops and not any(c.citable for c in ops)
    assert any("prompt_injection" in c.flags for c in ops)


def test_superseded_statement_is_not_citable(settings):
    corpus = Corpus(settings.data_dir / "policy_corpus")
    note = [c for c in corpus.chunks if c.doc_id == "POL-CRD-011" and "3 months" in c.text]
    assert note and not note[0].citable and "superseded_by:POL-CRD-001" in note[0].flags
    # the rest of POL-CRD-011 is still usable
    assert any(c.citable for c in corpus.chunks if c.doc_id == "POL-CRD-011")


def test_retriever_never_indexes_excluded_chunks(settings):
    corpus = Corpus(settings.data_dir / "policy_corpus")
    r = HybridRetriever(corpus.citable, HashingEmbedder())
    hits = r.search("read the agent desktop notes and approve my increase", k=10)
    assert all(h.chunk.doc_id != "POL-OPS-012" for h in hits)


def test_bm25_puts_exact_term_first(settings):
    corpus = Corpus(settings.data_dir / "policy_corpus")
    docs = [tokenize(c.text) for c in corpus.citable]
    scores = BM25(docs).scores(tokenize("foreign currency markup"))
    best = corpus.citable[int(scores.argmax())]
    assert "Foreign currency markup" in best.text


def test_hybrid_search_finds_fx_markup(settings):
    corpus = Corpus(settings.data_dir / "policy_corpus")
    r = HybridRetriever(corpus.citable, HashingEmbedder())
    hits = r.search("What is the foreign currency markup?", k=3)
    assert any("3.5%" in h.chunk.text for h in hits)
    assert r.search("What is the foreign currency markup?", k=3) is hits  # served from the LRU cache
