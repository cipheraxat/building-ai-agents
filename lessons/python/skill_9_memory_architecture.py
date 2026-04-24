"""
================================================================================
SKILL 9 — MEMORY ARCHITECTURE
================================================================================

ONE-LINE DEFINITION
-------------------
Memory architecture is splitting "what the agent knows" into FOUR distinct
stores — working, episodic, semantic, procedural — each with its own write
policy, read policy, retention, and privacy controls.


PART A — THEORY
================================================================================

WHY ONE BIG MEMORY ISN'T ENOUGH
-------------------------------
In Skill 1 we said "memory is a database, not a chat history". True, but a
*single* database is still wrong at scale. Real users produce thousands of
turns; you cannot stuff them all into the prompt, and you cannot blindly
vector-search them either (yesterday's typo will out-rank today's preference).

Cognitive science (and now industry consensus, post Letta/Mem0/Zep) splits
memory into four kinds. Production agents in 2026 do the same.


THE FOUR MEMORY TIERS
---------------------

  ┌─────────────────────────────────────────────────────────────────────────┐
  │ TIER          │ WHAT IT HOLDS              │ LIFETIME    │ STORAGE      │
  ├─────────────────────────────────────────────────────────────────────────┤
  │ WORKING       │ current turn's scratchpad  │ one request │ in-process   │
  │ EPISODIC      │ raw conversation history   │ days–months │ append log   │
  │ SEMANTIC      │ distilled facts about user │ "forever"   │ vector + KV  │
  │ PROCEDURAL    │ how-to / learned routines  │ "forever"   │ versioned KV │
  └─────────────────────────────────────────────────────────────────────────┘

  - WORKING:    "I just retrieved doc X; the user asked Y." Discarded after
                the response. Lives in the orchestrator.
  - EPISODIC:   "On Tue 14:32 the user said '...' and I replied '...'."
                Append-only. Source of truth for audits and replay.
  - SEMANTIC:   "User prefers metric units. Allergic to peanuts. Works at ACME."
                Distilled by a periodic CONSOLIDATION job from episodic.
  - PROCEDURAL: "To file an expense, call tool X with args Y; user approved
                this routine on 2026-03-12." Written by REFLECTION when an
                agent invents/learns a successful workflow.


THE TWO BACKGROUND JOBS
-----------------------
Memory tiers don't fill themselves. Two jobs run on a schedule:

  1. CONSOLIDATION (episodic → semantic): summarize recent episodes into
     stable facts. Deduplicates. Resolves contradictions ("user said vegan
     in Jan, now eats fish" → update, don't append).
  2. REFLECTION  (episodic → procedural): when an agent succeeds at a
     multi-step task, save the recipe so next time it can skip planning.


FORGETTING IS A FEATURE, NOT A BUG
----------------------------------
Three reasons memory must SHRINK over time:
  - Cost: vector indexes grow; queries slow.
  - Quality: stale facts ("user lives in Paris" — moved 2 years ago) hurt.
  - Compliance: GDPR/CCPA right-to-erasure is non-negotiable.

Mechanisms: TTL on episodic, decay-weighted scoring on semantic, hard delete
by user_id on demand.


PART B — PRACTICAL APPLICATIONS
================================================================================

REAL-WORLD PATTERNS
-------------------
- CHATGPT MEMORY (rolled GA 2024): semantic-only, user-visible, editable.
  Trade-off: no episodic = no audit trail.
- LETTA / MemGPT: explicit "core memory" (small, always in prompt) + "archival
  memory" (large, retrieved). Maps to working + semantic.
- ZEP: extracts a knowledge graph from episodic; queries hit graph + vectors.
  Wins on temporal reasoning ("when did the user mention X?").
- MEM0: open-source; ships the four-tier model out of the box.
- SLACK AI / NOTION AI: per-workspace semantic memory; isolation by tenant
  is the hardest engineering challenge, not the LLM.

VENDOR LANDSCAPE (Apr 2026)
---------------------------
- Vector store:     pgvector, Qdrant, Weaviate, Pinecone, Chroma.
- KV / metadata:    Postgres, Redis, DynamoDB.
- Managed memory:   Mem0 Cloud, Zep Cloud, Letta Cloud.
- Frameworks:       LangChain `*MemoryStore`, LlamaIndex `ChatMemoryBuffer`,
                    LangGraph checkpointer (working + episodic).

WHAT TO IMPLEMENT FIRST
-----------------------
For 90% of products: episodic (logged) + semantic (5–20 facts per user) is
enough. Add procedural only when you observe the agent re-planning the same
task daily. Add reflection only after consolidation is solid.

GDPR / CCPA / EU AI ACT (enforceable Aug 2026)
----------------------------------------------
You MUST be able to:
  - delete every memory tied to a user_id, on request, in <30 days.
  - export the user's memory in machine-readable form.
  - explain what a stored fact came from (provenance: episode id + turn).

Build the `forget(user_id)` and `export(user_id)` methods FIRST. Retro-fitting
them is a nightmare because semantic stores often lose provenance during
consolidation.


CODE WALKTHROUGH BELOW
----------------------
We implement, with stdlib only:
  1) Four memory classes (Working/Episodic/Semantic/Procedural).
  2) `consolidate()` — episodic → semantic (toy "summarizer").
  3) `forget(user_id)` — GDPR right-to-erasure across ALL tiers.
  4) A `MemoryManager` facade that routes reads/writes.
"""

from __future__ import annotations
from dataclasses import dataclass, field
from collections import defaultdict
from time import time
from typing import Iterable


# ============================================================================
# 1) WORKING MEMORY  — per-request scratchpad. Plain dict; dies with the request.
# ============================================================================

@dataclass
class WorkingMemory:
    scratch: dict = field(default_factory=dict)
    def put(self, k, v): self.scratch[k] = v
    def get(self, k):    return self.scratch.get(k)


# ============================================================================
# 2) EPISODIC MEMORY  — append-only log. Source of truth. Has TTL for forgetting.
# ============================================================================

@dataclass
class Episode:
    user_id: str
    role: str                     # "user" | "assistant" | "tool"
    text: str
    ts: float = field(default_factory=time)
    episode_id: int = 0           # set on append

class EpisodicMemory:
    def __init__(self, ttl_seconds: float = 60 * 60 * 24 * 90):  # 90 days
        self._log: list[Episode] = []
        self._ttl = ttl_seconds
        self._next_id = 1

    def append(self, ep: Episode) -> int:
        ep.episode_id = self._next_id; self._next_id += 1
        self._log.append(ep)
        return ep.episode_id

    def recent(self, user_id: str, n: int = 20) -> list[Episode]:
        cutoff = time() - self._ttl
        return [e for e in self._log if e.user_id == user_id and e.ts >= cutoff][-n:]

    def evict_expired(self) -> int:
        cutoff = time() - self._ttl
        before = len(self._log)
        self._log = [e for e in self._log if e.ts >= cutoff]
        return before - len(self._log)

    def forget_user(self, user_id: str) -> int:
        before = len(self._log)
        self._log = [e for e in self._log if e.user_id != user_id]
        return before - len(self._log)


# ============================================================================
# 3) SEMANTIC MEMORY  — distilled facts. Each fact has decay-weighted score
#    and PROVENANCE (which episode it came from) for auditability.
# ============================================================================

@dataclass
class Fact:
    user_id: str
    key: str                      # e.g., "diet", "city", "preferred_units"
    value: str
    confidence: float = 1.0
    last_seen: float = field(default_factory=time)
    source_episode_ids: list[int] = field(default_factory=list)

class SemanticMemory:
    def __init__(self, half_life_days: float = 60.0):
        # confidence halves every `half_life_days` of inactivity
        self._facts: dict[tuple[str, str], Fact] = {}
        self._half_life = half_life_days * 86_400.0

    def upsert(self, fact: Fact) -> None:
        key = (fact.user_id, fact.key)
        existing = self._facts.get(key)
        if existing and existing.value == fact.value:
            existing.confidence = min(1.0, existing.confidence + 0.2)
            existing.last_seen = time()
            existing.source_episode_ids.extend(fact.source_episode_ids)
        else:
            # Contradiction or new fact: overwrite (keep provenance trail).
            if existing:
                fact.source_episode_ids = existing.source_episode_ids + fact.source_episode_ids
            self._facts[key] = fact

    def get_all(self, user_id: str) -> list[Fact]:
        out = []
        now = time()
        for f in self._facts.values():
            if f.user_id != user_id:
                continue
            # Apply exponential decay so old facts naturally fall out.
            age = now - f.last_seen
            decayed = f.confidence * (0.5 ** (age / self._half_life))
            if decayed >= 0.1:
                out.append(f)
        return out

    def forget_user(self, user_id: str) -> int:
        keys = [k for k in self._facts if k[0] == user_id]
        for k in keys:
            del self._facts[k]
        return len(keys)


# ============================================================================
# 4) PROCEDURAL MEMORY  — versioned recipes the agent learned by reflection.
# ============================================================================

@dataclass
class Procedure:
    user_id: str
    name: str
    steps: list[str]
    version: int = 1
    success_count: int = 0

class ProceduralMemory:
    def __init__(self):
        self._procs: dict[tuple[str, str], Procedure] = {}

    def save(self, p: Procedure) -> None:
        key = (p.user_id, p.name)
        if key in self._procs:
            p.version = self._procs[key].version + 1
            p.success_count = self._procs[key].success_count
        self._procs[key] = p

    def record_success(self, user_id: str, name: str) -> None:
        p = self._procs.get((user_id, name))
        if p: p.success_count += 1

    def lookup(self, user_id: str, name: str) -> Procedure | None:
        return self._procs.get((user_id, name))

    def forget_user(self, user_id: str) -> int:
        keys = [k for k in self._procs if k[0] == user_id]
        for k in keys: del self._procs[k]
        return len(keys)


# ============================================================================
# 5) CONSOLIDATION  — episodic → semantic. Run on a schedule (e.g., nightly).
#    Real systems use an LLM as the "summarizer". Here we use rules.
# ============================================================================

def consolidate(user_id: str, episodic: EpisodicMemory, semantic: SemanticMemory) -> int:
    """Toy extractor: spots 'I am X' / 'I prefer X' / 'I live in X' patterns."""
    extracted = 0
    for ep in episodic.recent(user_id, n=200):
        if ep.role != "user":
            continue
        text = ep.text.lower()
        for pattern, key in [("i prefer ", "preference"),
                              ("i live in ", "city"),
                              ("i am allergic to ", "allergy")]:
            if pattern in text:
                value = text.split(pattern, 1)[1].split(".")[0].strip()
                semantic.upsert(Fact(user_id=user_id, key=key, value=value,
                                     source_episode_ids=[ep.episode_id]))
                extracted += 1
    return extracted


# ============================================================================
# 6) FACADE  — a single object the agent talks to; routes by tier.
# ============================================================================

@dataclass
class MemoryManager:
    working: WorkingMemory = field(default_factory=WorkingMemory)
    episodic: EpisodicMemory = field(default_factory=EpisodicMemory)
    semantic: SemanticMemory = field(default_factory=SemanticMemory)
    procedural: ProceduralMemory = field(default_factory=ProceduralMemory)

    # GDPR / CCPA right-to-erasure ------------------------------------------
    def forget(self, user_id: str) -> dict:
        return {
            "episodic":   self.episodic.forget_user(user_id),
            "semantic":   self.semantic.forget_user(user_id),
            "procedural": self.procedural.forget_user(user_id),
        }

    # GDPR portability ------------------------------------------------------
    def export(self, user_id: str) -> dict:
        return {
            "episodes":   [vars(e) for e in self.episodic.recent(user_id, n=10_000)],
            "facts":      [vars(f) for f in self.semantic.get_all(user_id)],
            "procedures": [vars(p) for k, p in self.procedural._procs.items() if k[0] == user_id],
        }


# ============================================================================
# 7) DEMO
# ============================================================================

def main() -> None:
    mm = MemoryManager()
    uid = "user-42"

    # Simulate a few turns -------------------------------------------------
    for text in ["I prefer metric units.",
                  "I live in Bengaluru.",
                  "I am allergic to peanuts.",
                  "What's the weather?"]:
        mm.episodic.append(Episode(user_id=uid, role="user", text=text))

    # Nightly consolidation job -------------------------------------------
    n = consolidate(uid, mm.episodic, mm.semantic)
    print(f"consolidated {n} facts")

    print("semantic facts now:")
    for f in mm.semantic.get_all(uid):
        print(f"  - {f.key}={f.value}  conf={f.confidence:.2f}  src={f.source_episode_ids}")

    # Procedural memory: agent learned a workflow --------------------------
    mm.procedural.save(Procedure(user_id=uid, name="file_expense",
                                  steps=["open form", "attach receipt", "submit"]))
    mm.procedural.record_success(uid, "file_expense")
    print("procedure:", mm.procedural.lookup(uid, "file_expense"))

    # GDPR: user requests deletion -----------------------------------------
    print("forget result:", mm.forget(uid))
    print("after forget — facts:", mm.semantic.get_all(uid))


if __name__ == "__main__":
    main()


"""
================================================================================
PART C — PITFALLS & ANTI-PATTERNS
================================================================================
❌ One giant vector index for "all memory". Old typos out-rank today's
   preferences. Split episodic from semantic.
❌ Consolidating with no provenance. When a user disputes a fact you cannot
   show them WHERE it came from. Always record source_episode_ids.
❌ Append-only semantic memory. Contradictions accumulate; the agent thinks
   the user is both vegan and a steak fan. Upsert with conflict resolution.
❌ No TTL or decay. Costs grow linearly with users * days. Schedule eviction.
❌ Bolt-on `forget(user_id)` after launch. Provenance gets lost during
   consolidation. Build it FIRST or you cannot ship to the EU.
❌ Storing PII in vector embeddings without need. Embeddings are mostly
   irreversible — but "mostly" is not "GDPR-compliant".

================================================================================
PRODUCTION CHECKLIST
================================================================================
[ ] Four tiers exist as separate stores (or at least separate tables).
[ ] Episodic is append-only and has a TTL.
[ ] Semantic facts have provenance (episode IDs) and decay weighting.
[ ] Consolidation runs on a schedule and resolves contradictions.
[ ] `forget(user_id)` deletes from EVERY tier and is tested in CI.
[ ] `export(user_id)` returns machine-readable, complete memory.
[ ] Per-tenant isolation enforced at the storage layer (RLS or separate DBs).
[ ] PII in embeddings is justified and documented.
[ ] Memory size + query latency dashboards per tier.
[ ] User-facing "memory inspector" UI for trust (cf. ChatGPT Memory).

================================================================================
FURTHER READING
================================================================================
- "MemGPT: Towards LLMs as Operating Systems" (Packer et al., 2023)
- Zep blog: temporal knowledge graphs for agent memory
- mem0.ai docs (open-source four-tier impl)
- LangGraph Checkpointer + Store APIs
"""
