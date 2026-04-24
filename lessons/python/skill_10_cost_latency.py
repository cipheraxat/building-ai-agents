"""
================================================================================
SKILL 10 — COST & LATENCY ENGINEERING
================================================================================

ONE-LINE DEFINITION
-------------------
Cost & latency engineering is treating tokens, dollars, and milliseconds as
first-class SLOs — enforced by caching, model routing, streaming, and hard
budgets — instead of "we'll optimize later".


PART A — THEORY
================================================================================

WHY THIS SKILL IS NEW
---------------------
2023: token costs were the dominant pain. Optimization meant "shorter prompt".
2024–25: per-token prices fell ~10×, but agent loops grew context 10–100×.
A single multi-agent task can now spend $1–$5 in tokens AND take 30 s. By
2026, FinOps for AI is a CFO line item; latency budgets are PM-owned SLOs.

You will be asked TWO questions in every design review now:
  1. What is the p95 latency budget for this user journey?
  2. What is the $/request budget, and what enforces it?

If you cannot answer with numbers, you do not yet have a production agent.


THE FOUR LEVERS
---------------
You optimize cost & latency with the same four tools, in this order of impact:

  1. CACHE     — don't pay twice for the same answer (or near-same).
  2. ROUTE     — send the easy 80% to a cheap/fast model; escalate the rest.
  3. STREAM    — show first token in <1 s even if total takes 10 s (perceived
                 latency dominates real latency in user trust studies).
  4. BUDGET    — hard cap $/request and max_tokens; fail closed, not open.

PARALLELIZATION (virtual threads / asyncio) is a 5th lever for tool calls
specifically, but it doesn't reduce LLM cost.


CACHING: THREE FLAVORS
----------------------
  - EXACT (prompt-hash → response):     cheap, hits ~10–20% in chat agents.
  - SEMANTIC (embed-similar → response): hits 30–60%, risk: false matches.
  - PROVIDER-NATIVE PROMPT CACHE
        OpenAI prompt cache (auto, prefix ≥1024 tok, 50% off cached).
        Anthropic prompt caching (explicit cache_control, 90% off, 5-min TTL).
        Both are now the single biggest cost win for long-system-prompt agents.

Always add exact + provider-native first. Add semantic only with a guardrail
test set, because false hits silently give wrong answers.


MODEL ROUTING (CASCADE)
-----------------------
Pattern: ask the cheap model first; if its confidence is low (or a verifier
disagrees) escalate to the expensive model. Saves 50–80% on real workloads.

   user → router → [cheap model] →─yes─→ return
                            │
                            └─low conf → [expensive model] → return

The router itself is usually a small classifier (or a heuristic on prompt
length, contains-code, contains-math, etc.). Avoid using a big LLM as router
— that defeats the point.


LATENCY: WHERE THE TIME GOES
----------------------------
A typical agent request, broken down:

   network round-trip        50–200 ms
   prompt eval (TTFT)       200–800 ms   ← shrinks dramatically with cache
   token generation          20–80 ms/tok
   tool calls (sequential)  500–5000 ms  ← parallelize with asyncio
   retrieval                100–500 ms

Two consequences:
  - STREAMING wins because TTFT < total. First-token in 600 ms feels fast
    even if last-token is 8 s away.
  - SEQUENTIAL TOOL CALLS are the silent killer. Three tools at 800 ms each
    is 2.4 s if sequential, ~800 ms if parallel.


PART B — PRACTICAL APPLICATIONS
================================================================================

REAL PATTERNS THAT WORK
-----------------------
- HARVEY (legal AI):  routes citations check to a small fine-tuned model;
  drafts to GPT-4-class. Cuts cost ~70% with no quality drop.
- CURSOR / WINDSURF:  aggressive prompt caching on the system prompt + open
  files; "Tab" completions stream from a small model, "Cmd-K" edits use a
  big one.
- PERPLEXITY:         streams first token in <500 ms; the search results render
  while the LLM is still writing. Perceived latency drives retention.
- LINEAR ASKS / NOTION AI: per-org $/month budgets enforced at the gateway
  layer; degrade gracefully (smaller model + warning) instead of erroring.

VENDOR LANDSCAPE (Apr 2026)
---------------------------
- Caches:        Redis (exact), GPTCache, Helicone, Portkey (drop-in).
- Routers:       OpenRouter, Martian, NotDiamond, Portkey routing rules.
- Observability: Langfuse, LangSmith, Helicone (cost per trace).
- Gateways:      LiteLLM, Portkey — unify SDKs, attach budgets, log spend.

WHAT TO BUILD FIRST
-------------------
1. Per-request `$ spent` and `tokens used` recorded in the trace (Skill 6).
2. Hard `max_tokens` and `max_$` enforced in the orchestrator.
3. Provider-native prompt cache turned on (one config flag, huge win).
4. Streaming surfaced to the UI.
5. THEN consider semantic cache and model router.

ANTI-GOAL: micro-optimization. Don't shave 50 ms off a 5 s request. Find the
2 s tool call and parallelize or cache it.


CODE WALKTHROUGH BELOW
----------------------
We implement, with stdlib only:
  1) `ExactCache`             — prompt hash → response.
  2) `SemanticCache`           — toy embedding + cosine; threshold gated.
  3) `ModelRouter`             — cheap model first, escalate on low confidence.
  4) `BudgetGuard`             — raises BudgetExceeded if $/tokens cap hit.
  5) `LatencyTracker`          — p50 / p95 / p99 from a sliding window.
The `cheap_model` and `expensive_model` are functions so you can swap in
real APIs without touching the orchestration.
"""

from __future__ import annotations
import hashlib, math, time, statistics
from collections import Counter, deque
from dataclasses import dataclass, field
from typing import Callable


# ============================================================================
# 1) EXACT CACHE  — prompt hash → (response, cost, ts). Wins on repeat queries.
# ============================================================================

@dataclass
class CacheEntry:
    response: str
    cost_usd: float
    ts: float

class ExactCache:
    def __init__(self, ttl_seconds: float = 3600):
        self._store: dict[str, CacheEntry] = {}
        self._ttl = ttl_seconds
        self.hits = 0; self.misses = 0

    @staticmethod
    def _key(prompt: str) -> str:
        return hashlib.sha256(prompt.encode()).hexdigest()

    def get(self, prompt: str) -> CacheEntry | None:
        e = self._store.get(self._key(prompt))
        if e and (time.time() - e.ts) <= self._ttl:
            self.hits += 1
            return e
        self.misses += 1
        return None

    def put(self, prompt: str, response: str, cost_usd: float) -> None:
        self._store[self._key(prompt)] = CacheEntry(response, cost_usd, time.time())


# ============================================================================
# 2) SEMANTIC CACHE  — embed-similar prompts hit the same cached answer.
#    Toy bag-of-words embedding (same as Skill 3) so the file runs offline.
#    PRODUCTION: use a real embedder + a vector DB; gate with eval set.
# ============================================================================

def _embed(text: str) -> Counter:
    return Counter(text.lower().split())

def _cosine(a: Counter, b: Counter) -> float:
    if not a or not b: return 0.0
    dot = sum(a[k] * b.get(k, 0) for k in a)
    na = math.sqrt(sum(v * v for v in a.values()))
    nb = math.sqrt(sum(v * v for v in b.values()))
    return dot / (na * nb) if na and nb else 0.0

class SemanticCache:
    def __init__(self, threshold: float = 0.92):
        self._entries: list[tuple[Counter, str, str]] = []   # (vec, prompt, response)
        self._threshold = threshold
        self.hits = 0; self.misses = 0

    def get(self, prompt: str) -> str | None:
        v = _embed(prompt)
        best, best_score = None, 0.0
        for vec, _p, resp in self._entries:
            s = _cosine(v, vec)
            if s > best_score:
                best, best_score = resp, s
        if best and best_score >= self._threshold:
            self.hits += 1
            return best
        self.misses += 1
        return None

    def put(self, prompt: str, response: str) -> None:
        self._entries.append((_embed(prompt), prompt, response))


# ============================================================================
# 3) MODEL ROUTER (CASCADE)  — cheap first; escalate on low confidence.
#    Real systems use a tiny classifier; we use prompt-length + keyword rules.
# ============================================================================

@dataclass
class ModelResponse:
    text: str
    confidence: float
    cost_usd: float
    model: str

def cheap_model(prompt: str) -> ModelResponse:
    # Pretend a small/fast model answers. Confidence is high for short
    # general prompts, low when the prompt mentions code/math/legal.
    confident = not any(w in prompt.lower() for w in ("code", "proof", "contract", "diagnose"))
    return ModelResponse(
        text=f"[cheap] echo: {prompt[:60]}",
        confidence=0.9 if confident else 0.4,
        cost_usd=0.0001 * max(1, len(prompt) // 100),
        model="cheap-7b",
    )

def expensive_model(prompt: str) -> ModelResponse:
    return ModelResponse(
        text=f"[expensive] careful answer to: {prompt[:60]}",
        confidence=0.97,
        cost_usd=0.002 * max(1, len(prompt) // 100),
        model="frontier-200b",
    )

@dataclass
class ModelRouter:
    threshold: float = 0.6

    def call(self, prompt: str) -> ModelResponse:
        first = cheap_model(prompt)
        if first.confidence >= self.threshold:
            return first
        # Escalate. Keep the cheap-model attempt in the trace for debugging.
        second = expensive_model(prompt)
        second.cost_usd += first.cost_usd        # we DID pay for the cheap try
        return second


# ============================================================================
# 4) BUDGET GUARD  — hard caps on $ and tokens per request. Fail CLOSED.
# ============================================================================

class BudgetExceeded(Exception): ...

@dataclass
class BudgetGuard:
    max_usd: float = 0.05
    max_tokens: int = 20_000
    spent_usd: float = 0.0
    spent_tokens: int = 0

    def charge(self, usd: float, tokens: int) -> None:
        self.spent_usd += usd
        self.spent_tokens += tokens
        if self.spent_usd > self.max_usd:
            raise BudgetExceeded(f"${self.spent_usd:.4f} > ${self.max_usd}")
        if self.spent_tokens > self.max_tokens:
            raise BudgetExceeded(f"{self.spent_tokens} tok > {self.max_tokens}")


# ============================================================================
# 5) LATENCY TRACKER  — sliding-window p50/p95/p99. SLO-grade observability
#    is in Skill 6; this is the *summary* you put on a dashboard.
# ============================================================================

class LatencyTracker:
    def __init__(self, window: int = 1000):
        self._samples: deque[float] = deque(maxlen=window)

    def record(self, ms: float) -> None:
        self._samples.append(ms)

    def percentile(self, p: float) -> float:
        if not self._samples: return 0.0
        s = sorted(self._samples)
        k = max(0, min(len(s) - 1, int(round(p / 100 * (len(s) - 1)))))
        return s[k]

    def report(self) -> dict:
        if not self._samples: return {"n": 0}
        return {"n": len(self._samples),
                "p50": round(self.percentile(50), 1),
                "p95": round(self.percentile(95), 1),
                "p99": round(self.percentile(99), 1),
                "mean": round(statistics.mean(self._samples), 1)}


# ============================================================================
# 6) ORCHESTRATOR  — wire cache → router → budget → tracker for one request.
# ============================================================================

@dataclass
class Orchestrator:
    exact: ExactCache       = field(default_factory=ExactCache)
    semantic: SemanticCache = field(default_factory=SemanticCache)
    router: ModelRouter     = field(default_factory=ModelRouter)
    latency: LatencyTracker = field(default_factory=LatencyTracker)

    def answer(self, prompt: str, budget: BudgetGuard) -> str:
        t0 = time.perf_counter()
        try:
            # 1. Exact cache: cheapest possible win.
            hit = self.exact.get(prompt)
            if hit:
                return f"{hit.response}  (exact-cache, $0)"
            # 2. Semantic cache: still cheap, slight risk.
            sem = self.semantic.get(prompt)
            if sem:
                return f"{sem}  (semantic-cache, $0)"
            # 3. Real call via the router.
            resp = self.router.call(prompt)
            budget.charge(usd=resp.cost_usd, tokens=len(prompt.split()) * 2)
            self.exact.put(prompt, resp.text, resp.cost_usd)
            self.semantic.put(prompt, resp.text)
            return f"{resp.text}  ({resp.model}, ${resp.cost_usd:.4f})"
        finally:
            self.latency.record((time.perf_counter() - t0) * 1000)


# ============================================================================
# 7) DEMO
# ============================================================================

def main() -> None:
    orch = Orchestrator()
    budget = BudgetGuard(max_usd=0.05)

    prompts = [
        "What is the capital of France?",
        "What is the capital of France?",          # exact cache hit
        "Capital of France please?",                # semantic cache hit
        "Diagnose this Python stack trace please.", # routes to expensive
        "Hello, how are you?",                      # cheap model
    ]
    for p in prompts:
        print(orch.answer(p, budget))

    print("\nlatency:", orch.latency.report())
    print(f"exact   hits/misses: {orch.exact.hits}/{orch.exact.misses}")
    print(f"semantic hits/misses: {orch.semantic.hits}/{orch.semantic.misses}")
    print(f"spent: ${budget.spent_usd:.4f}  tokens: {budget.spent_tokens}")


if __name__ == "__main__":
    main()


"""
================================================================================
PART C — PITFALLS & ANTI-PATTERNS
================================================================================
❌ "We'll optimize cost later." Token spend grows faster than DAU. By the
   time a CFO notices, the architecture is hard to change.
❌ Semantic cache without an eval set. False matches return wrong answers
   to confidently-asked questions. Threshold is NOT one-size-fits-all.
❌ Using a big LLM as your router. You're paying frontier prices to decide
   whether to pay frontier prices. Use a classifier or heuristics.
❌ No streaming. p95 of 6 s feels broken; p95 of 6 s with 400 ms TTFT feels
   thoughtful. Same numbers, different product.
❌ Budgets enforced only in dashboards. By the time you see the spike you've
   already paid. Enforce in the request path; fail closed.
❌ Sequential tool calls when they're independent. asyncio.gather / virtual
   threads turn 4 s into 1 s for free.
❌ Ignoring provider prompt cache. It's a config flag for ~50–90% off on
   long system prompts. The single highest-ROI change in 2026.

================================================================================
PRODUCTION CHECKLIST
================================================================================
[ ] Per-request $ and tokens recorded in every trace (Skill 6).
[ ] Hard max_$ AND max_tokens per request, enforced in the path.
[ ] Provider-native prompt cache enabled (OpenAI / Anthropic).
[ ] Exact-prompt cache in front of every LLM call.
[ ] Semantic cache (if used) gated by an eval set + threshold tuning.
[ ] Model router with measured win rate of cheap vs expensive.
[ ] Streaming end-to-end; TTFT tracked separately from total latency.
[ ] Independent tool calls run in parallel.
[ ] Per-org / per-tenant $ budgets; degrade gracefully when exceeded.
[ ] p50/p95/p99 latency dashboards, alerts on regression.

================================================================================
FURTHER READING
================================================================================
- OpenAI prompt caching docs; Anthropic prompt caching cookbook
- Helicone / Langfuse / Portkey blog posts on real cost breakdowns
- "Latency Numbers Every Programmer Should Know" (Dean) — still relevant
- NotDiamond / Martian / OpenRouter on model routing benchmarks
"""
