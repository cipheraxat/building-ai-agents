"""
================================================================================
SKILL 3 — RETRIEVAL ENGINEERING (RAG)
================================================================================

ONE-LINE DEFINITION
-------------------
RAG (Retrieval-Augmented Generation) is the practice of fetching the most
relevant pieces of your private knowledge BEFORE prompting the LLM, so the
model answers from facts you control instead of from its training data.


PART A — THEORY
================================================================================

THE PROBLEM RAG SOLVES
----------------------
LLMs have two fundamental limitations:
  1. They know nothing about your company's data, customers, or events
     after their training cutoff.
  2. Even if you stuff a 200k-token context with documents, models exhibit
     "lost in the middle": they pay attention to the start and end of long
     contexts and skim the middle. The right answer in chunk 37 of 50 gets
     missed.

RAG attacks both: keep your knowledge in a database; at query time, retrieve
the FEW most relevant pieces and put just those in the prompt. Smaller
prompts are faster, cheaper, and produce more accurate answers.


THE STANDARD PIPELINE
---------------------
    raw documents
        │
        ▼   1) CHUNK    — split into ~paragraph-sized pieces with overlap
        ▼   2) EMBED    — convert each chunk to a fixed-length vector
        ▼   3) STORE    — index vectors in a database
        │
    user query
        │
        ▼   4) SEARCH   — find chunks whose vectors are nearest the query's
        ▼   5) RE-RANK  — reorder top-K with a smarter, slower scorer
        ▼   6) PROMPT   — inject top-N chunks + cite their IDs

Memorize this pipeline. Every "RAG framework" (LangChain, LlamaIndex,
Haystack, Vertex AI Search) is a different way to assemble these six steps.


WHY VECTOR SIMILARITY WORKS (BRIEFLY)
-------------------------------------
A modern embedding model (OpenAI text-embedding-3, Cohere embed-v3, BGE,
E5) maps text into a high-dimensional vector such that semantically similar
texts end up geometrically close. "How do I cancel my subscription?" and
"Steps to terminate my plan" land near each other; "How do I bake bread?"
lands far away. Cosine similarity measures the angle between vectors —
ignoring length differences (short query vs long document).


CHUNKING — THE BIGGEST KNOB
---------------------------
The single highest-impact decision in RAG. Defaults to start with:
  - Size: 200–500 tokens.
  - Overlap: 10–20% of size.
  - Boundary: prefer paragraph/sentence boundaries over hard cuts.

Too small: chunks lose context ("it" refers to what?). Too large: embeddings
become diffuse — one vector cannot represent 5 paragraphs well, and you
waste prompt budget.

Specialized strategies you'll encounter:
  - SEMANTIC CHUNKING: split when adjacent sentence embeddings diverge.
  - PARENT-CHILD: embed small chunks but retrieve the larger parent.
  - HIERARCHICAL: index summaries of sections AND raw chunks; route based
    on query specificity.


VECTOR SEARCH IS NOT THE WHOLE STORY
------------------------------------
Pure vector search is bad at EXACT-token queries: SKUs, error codes, names,
phone numbers. The fix is HYBRID SEARCH:
  - vector search for semantic recall,
  - BM25 (classical keyword search) for exact recall,
  - reciprocal-rank fusion to merge the two ranked lists.
Most production RAG systems run hybrid by default.


RE-RANKERS — CHEAP PRECISION BOOST
----------------------------------
Vector search is fast but coarse. A re-ranker re-scores the top-K (e.g.
20 candidates) with a more expensive model that reads the query and the
chunk together (a "cross-encoder"). Typical cost: ~50ms. Typical lift:
+10-20% recall@k. This is one of the highest ROI additions to a RAG system.

Production options: Cohere Rerank API, BGE-reranker-large, Voyage rerank.


EVALUATION — DON'T SHIP RAG YOU HAVEN'T MEASURED
------------------------------------------------
Two metrics, both simple, both essential:
  - RETRIEVAL RECALL@K: did the right chunk appear in the top K? (You need
    a labeled set: <query, chunk_id>.)
  - END-TO-END FAITHFULNESS: does the answer cite the chunks it used, and
    are the citations correct? (LLM-as-judge works here.)
A RAG system without recall@k is a system that gets worse silently every
time you "improve" it.


PART B — PRACTICAL APPLICATIONS
================================================================================

WHO USES RAG IN PRODUCTION
--------------------------
- Notion AI Q&A: indexes your workspace; answers from your own docs with
  citations.
- Glean: enterprise search across Slack/Drive/Confluence; vector + keyword
  hybrid + permission-aware filtering.
- GitHub Copilot Chat: retrieves relevant code from your repo before
  answering "how does X work in this codebase?".
- Customer support copilots (Zendesk, Intercom): retrieve KB articles
  scoped to the customer's product/plan.
- Legal/medical assistants: retrieve case law / clinical guidelines with
  strict source-grounding requirements.


WHEN RAG IS THE WRONG TOOL
--------------------------
- Math / code execution → use a tool (calculator, sandbox), not retrieval.
- Real-time data (stock price now) → use an API, not a vector store.
- Reasoning over MANY documents at once → consider a different pattern
  (map-reduce summarization, agent that reads sequentially).
- Stable structured data → SQL is faster and more accurate than RAG over
  CSVs. Use a text-to-SQL approach.


PERMISSIONS & MULTI-TENANCY
---------------------------
The single most-often-skipped requirement: "user A must not see chunks from
user B's documents". Two patterns:
  1. PER-TENANT INDEX: separate vector store per customer. Strongest
     isolation, harder to scale to many small tenants.
  2. METADATA FILTER: single index, every chunk tagged with tenant_id and
     ACLs; query filters by tenant. Cheaper, requires careful enforcement.
Get this wrong and your launch becomes a security incident.


COST KNOBS YOU WILL TURN
------------------------
- Embedding model dimension: smaller = cheaper storage AND faster search.
- Top-K at retrieval: smaller = less re-ranking cost AND less prompt cost.
- Re-rank only when the top-1 vector score is below a threshold (skip when
  the vector hit is obviously great).
- Cache embeddings of common queries.


CODE WALKTHROUGH BELOW
----------------------
This file uses BAG-OF-WORDS embeddings instead of a real model so the
lesson runs offline with zero installs. The PIPELINE SHAPE is identical to
production. Swap `embed()` for openai.embeddings.create(...) and the rest
works unchanged.
================================================================================
"""

from __future__ import annotations
from collections import Counter
from dataclasses import dataclass
import math
import re


# ============================================================================
# 1) CHUNKING — split with overlap
# ----------------------------------------------------------------------------
# Why overlap? The information at the boundary belongs to BOTH neighboring
# chunks. Without overlap, a sentence that bridges two ideas is split and
# both chunks lose context.
# ============================================================================
def chunk(text: str, size: int = 40, overlap: int = 10) -> list[str]:
    words = text.split()
    out: list[str] = []
    i = 0
    while i < len(words):
        out.append(" ".join(words[i : i + size]))
        # Step forward by (size - overlap). MUST be > 0 — guard size > overlap.
        i += size - overlap
    return out


# ============================================================================
# 2) EMBEDDING — text -> vector
# ----------------------------------------------------------------------------
# Toy implementation: term-frequency. Same INTERFACE as a real embedder,
# only the implementation differs. Cosine similarity over TF vectors gives
# you a baseline strong enough to demonstrate the pipeline behaviour.
# ============================================================================
TOKEN = re.compile(r"[a-z]+")


def embed(text: str) -> Counter:
    return Counter(TOKEN.findall(text.lower()))


def cosine(a: Counter, b: Counter) -> float:
    """cos(θ) = (a·b) / (|a||b|).  Range: -1..1.  Magnitude-independent."""
    keys = set(a) | set(b)
    dot = sum(a[k] * b[k] for k in keys)
    na = math.sqrt(sum(v * v for v in a.values()))
    nb = math.sqrt(sum(v * v for v in b.values()))
    return dot / (na * nb) if na and nb else 0.0


# ============================================================================
# 3) VECTOR STORE — linear scan (replace with HNSW for >100k chunks)
# ----------------------------------------------------------------------------
# Real options: Qdrant, Chroma, Weaviate, Pinecone, pgvector (Postgres
# extension — start here if you already use Postgres), Milvus, Vespa.
# ============================================================================
@dataclass
class Doc:
    id: str        # human-readable id like "policy#0" — used for citations
    text: str      # the original chunk — needed for the final prompt
    vec: Counter   # the embedding


class VectorStore:
    def __init__(self) -> None:
        self.docs: list[Doc] = []

    def add(self, doc_id: str, text: str) -> None:
        for i, ch in enumerate(chunk(text)):
            self.docs.append(Doc(f"{doc_id}#{i}", ch, embed(ch)))

    def search(self, query: str, k: int = 5) -> list[tuple[float, Doc]]:
        # 1) embed query with the SAME function used at indexing time
        # 2) score every doc, return top-k
        # In production, the DB does step 2 in O(log N) via HNSW.
        q = embed(query)
        scored = [(cosine(q, d.vec), d) for d in self.docs]
        scored.sort(key=lambda x: x[0], reverse=True)
        return scored[:k]


# ============================================================================
# 4) RE-RANKER — cheap precision boost
# ----------------------------------------------------------------------------
# Real: a cross-encoder model that takes (query, doc) and outputs a score.
# Toy: blend the original similarity with query-term coverage. Captures the
# spirit (use a richer signal than vector similarity alone).
# ============================================================================
def rerank(query: str, candidates: list[tuple[float, Doc]]) -> list[Doc]:
    q_terms = set(TOKEN.findall(query.lower()))

    def score(item):
        sim, doc = item
        d_terms = set(TOKEN.findall(doc.text.lower()))
        coverage = len(q_terms & d_terms) / max(1, len(q_terms))
        return 0.4 * sim + 0.6 * coverage

    return [d for _, d in sorted(candidates, key=score, reverse=True)]


# ============================================================================
# 5) PROMPT ASSEMBLY
# ----------------------------------------------------------------------------
# Three rules:
#   - Top-3 only. More chunks ≠ better answer; usually worse.
#   - Each chunk is prefixed with its id so the model can CITE.
#   - "Answer ONLY from context" — the highest-impact prompt instruction
#     for reducing hallucination in RAG systems.
# ============================================================================
def build_prompt(query: str, docs: list[Doc]) -> str:
    context = "\n".join(f"[{d.id}] {d.text}" for d in docs[:3])
    return (
        f"Answer using ONLY the context. Cite source ids in [brackets].\n"
        f"If the context does not contain the answer, say so.\n\n"
        f"CONTEXT:\n{context}\n\nQ: {query}"
    )


# ============================================================================
# DEMO
# ============================================================================
if __name__ == "__main__":
    store = VectorStore()
    store.add("policy", (
        "Refunds are issued within 14 days of purchase. "
        "Items must be unused and in original packaging. "
        "Shipping fees are non-refundable. "
        "Digital goods cannot be refunded once downloaded."
    ))
    store.add("shipping", (
        "Standard shipping takes 3-5 business days. "
        "Express shipping takes 1-2 business days for an extra fee. "
        "International orders ship in 7-14 business days."
    ))

    query = "Can I get a refund on shipping fees?"
    raw = store.search(query, k=5)
    reranked = rerank(query, raw)

    print("--- final prompt ---")
    print(build_prompt(query, reranked))


# ============================================================================
# PART C — PITFALLS & ANTI-PATTERNS
# ============================================================================
# ❌  Embedding queries with one model and documents with another. → gibberish.
# ❌  Reusing chunks across embedding-model upgrades. → silently broken;
#       must re-embed the entire corpus when changing models.
# ❌  No re-embed pipeline when documents change. → stale answers.
# ❌  No tenant filter on multi-tenant queries. → security incident.
# ❌  Top-K too high. → context bloat, "lost in the middle", higher cost.
# ❌  Pure vector search for keyword-heavy queries (SKUs, error codes).
#       → use hybrid (vector + BM25).
# ❌  No retrieval evaluation set. → you can't tell if a change helped.
# ❌  Trusting the LLM's citations without verifying. → models DO fabricate
#       plausible-looking ids. Verify in code that cited ids appear in
#       the prompt.
#
# PRODUCTION CHECKLIST
# --------------------
# [ ] Chunk size + overlap chosen by experiment, not by gut.
# [ ] Hybrid search (vector + BM25) for keyword-heavy domains.
# [ ] Re-ranker on top-K before prompt assembly.
# [ ] Top-N (in prompt) ≤ 5 unless measured otherwise.
# [ ] "Answer only from context, cite sources, say so if missing" in prompt.
# [ ] Recall@k tracked against a labeled set.
# [ ] Citations validated post-generation against the actual prompt.
# [ ] Per-tenant filtering enforced at the DB query level.
# [ ] Re-embed pipeline documented and runnable for model upgrades.
#
# FURTHER READING
# ---------------
# - "Lost in the Middle: How Language Models Use Long Contexts" (Liu 2023).
# - Anthropic's "Contextual Retrieval" blog post (chunk-level context prefix).
# - Cohere's Rerank API docs — best plug-and-play re-ranker.
# - Pgvector docs — RAG without leaving Postgres.
# - RAGAS / TruLens — RAG evaluation frameworks worth knowing.
# ============================================================================
