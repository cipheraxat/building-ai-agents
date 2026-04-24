"""
================================================================================
SKILL 11 — DEPLOYMENT & LIFECYCLE
================================================================================

ONE-LINE DEFINITION
-------------------
Treat prompts, models, and tool versions as **first-class deployable artifacts**
— versioned, canaried, gated by eval, and rollback-able — exactly like code.


PART A — THEORY
================================================================================

WHY THIS SKILL EXISTS
---------------------
A "prompt change" is a production deploy. In 2023 most teams edited prompts
in code, shipped on every push, and discovered regressions in user complaints.
By 2026 the mature shape is:

  prompt-as-artifact  →  versioned in a registry  →  promoted via stages
       (dev → staging → 1% canary → 10% → 100%)  →  rollback-able instantly

The same applies to MODEL VERSION pinning (gpt-4o vs gpt-4o-2025-11-20),
TOOL VERSIONS, and EVAL SET versions. If you cannot answer "what exact
prompt+model+tool combo served request X yesterday at 14:32?", you cannot
debug regressions.


THE FOUR LIFECYCLE STAGES
-------------------------
   ┌──────────────────────────────────────────────────────────────────────┐
   │ STAGE       │ WHO SEES IT      │ GATING                              │
   ├──────────────────────────────────────────────────────────────────────┤
   │ dev         │ engineer only    │ unit tests pass                     │
   │ staging     │ internal QA      │ eval score ≥ baseline               │
   │ canary      │ 1–10% traffic    │ live metrics within tolerance       │
   │ prod        │ 100% traffic     │ canary held for N hours, no regress │
   └──────────────────────────────────────────────────────────────────────┘


THE FOUR ARTIFACTS YOU MUST PIN
-------------------------------
1. PROMPT     — versioned text + variables schema.
2. MODEL      — exact dated build (`gpt-4o-2025-11-20`, not `gpt-4o`).
3. TOOLS      — each MCP tool has a semver; pin the set.
4. EVAL SET   — fixed cases + grader version. Eval drift = signal drift.

Pin all four together as a "release candidate". Promote as a unit.


SHADOW TRAFFIC (THE SECRET WEAPON)
----------------------------------
Before canary, send a copy of live traffic to the new candidate WITHOUT
returning its responses. Compare side-by-side. Catches regressions canary
won't, because no real user is harmed during shadow.


PART B — PRACTICAL APPLICATIONS
================================================================================

REAL PATTERNS
-------------
- ANTHROPIC / OPENAI deprecation cycles: dated model snapshots stay live
  for ~12 months. Pin them or you'll wake up to a silent quality shift.
- LANGSMITH / LANGFUSE / BRAINTRUST: prompt registries with eval-gated
  promotion. Standard 2026 stack.
- LAUNCHDARKLY / STATSIG: feature flags drive the canary % per user cohort.
- CURSOR / GITHUB COPILOT: canary new prompts to internal employees first
  ("dogfood ring") for 1–2 weeks before customer canary.

VENDOR LANDSCAPE (Apr 2026)
---------------------------
- Prompt registries:  LangSmith Hub, Langfuse, Braintrust, Helicone Prompts,
                      PromptLayer, Pezzo.
- Feature flags:      LaunchDarkly, Statsig, Unleash, Split.io.
- Model gateways:     LiteLLM, Portkey — abstract model versions; A/B at
                      gateway level.
- CI eval:            promptfoo, DeepEval — run eval as a GitHub Action.

WHAT TO BUILD FIRST
-------------------
1. Pin the model to a DATED snapshot in production config.
2. Move prompts out of code into a registry (or just `prompts/v1.txt` files).
3. Add an eval gate to CI that blocks merge on regression.
4. THEN add canary % via a feature flag.


CODE WALKTHROUGH BELOW
----------------------
We implement, with stdlib only:
  1) `PromptRegistry`   — version + checksum prompts.
  2) `Release`           — pinned bundle (prompt+model+tools+eval).
  3) `EvalGate`          — pass/fail vs baseline; mirrors a CI gate.
  4) `CanaryRouter`      — sticky % bucket per user_id.
  5) `Deployer`          — promote dev→staging→canary→prod; rollback.
"""

from __future__ import annotations
import hashlib
from dataclasses import dataclass, field
from typing import Callable


# ============================================================================
# 1) PROMPT REGISTRY — every prompt has a version + checksum. Auditable.
# ============================================================================

@dataclass(frozen=True)
class PromptVersion:
    name: str
    version: int
    text: str
    checksum: str

    @staticmethod
    def of(name: str, version: int, text: str) -> "PromptVersion":
        h = hashlib.sha256(text.encode()).hexdigest()[:12]
        return PromptVersion(name=name, version=version, text=text, checksum=h)


class PromptRegistry:
    def __init__(self):
        self._versions: dict[tuple[str, int], PromptVersion] = {}

    def publish(self, name: str, text: str) -> PromptVersion:
        existing = [v for (n, _v), v in self._versions.items() if n == name]
        ver = max((v.version for v in existing), default=0) + 1
        pv = PromptVersion.of(name, ver, text)
        self._versions[(name, ver)] = pv
        return pv

    def get(self, name: str, version: int) -> PromptVersion:
        return self._versions[(name, version)]


# ============================================================================
# 2) RELEASE — pinned bundle of (prompt, model, tools, eval). The unit of
#    promotion. If you change ANY field, you cut a new release.
# ============================================================================

@dataclass(frozen=True)
class Release:
    id: str
    prompt: PromptVersion
    model: str                # MUST be a dated snapshot, not a moving alias
    tool_versions: tuple[tuple[str, str], ...]   # ((tool_name, semver), ...)
    eval_set_version: int


# ============================================================================
# 3) EVAL GATE — blocks promotion on regression. Mirrors a CI step.
# ============================================================================

@dataclass
class EvalReport:
    score: float
    passed: int
    total: int

@dataclass
class EvalGate:
    baseline: float           # current prod score
    tolerance: float = 0.02   # allow tiny noise; never accept silent drops

    def allow(self, candidate: EvalReport) -> tuple[bool, str]:
        if candidate.score + self.tolerance < self.baseline:
            return False, f"REGRESSION {candidate.score:.3f} < {self.baseline:.3f}"
        return True, f"OK {candidate.score:.3f} ≥ {self.baseline - self.tolerance:.3f}"


# ============================================================================
# 4) CANARY ROUTER — sticky % bucket per user_id. Same user always gets the
#    same release within a deploy → no A/B "flip-flop" experience.
# ============================================================================

@dataclass
class CanaryRouter:
    stable: Release
    candidate: Release | None = None
    percent: int = 0          # 0..100; % of users routed to candidate

    def route(self, user_id: str) -> Release:
        if not self.candidate or self.percent == 0:
            return self.stable
        # Stable hash bucket; same user_id → same bucket across requests.
        bucket = int(hashlib.sha256(user_id.encode()).hexdigest(), 16) % 100
        return self.candidate if bucket < self.percent else self.stable


# ============================================================================
# 5) DEPLOYER — staged promotion + instant rollback.
# ============================================================================

@dataclass
class Deployer:
    router: CanaryRouter
    history: list[str] = field(default_factory=list)   # for rollback / audit

    def stage(self, candidate: Release, gate: EvalGate, eval_fn: Callable[[Release], EvalReport]) -> str:
        # 1. Run eval on the candidate first; never canary an unproven release.
        report = eval_fn(candidate)
        ok, msg = gate.allow(report)
        if not ok:
            self.history.append(f"BLOCKED {candidate.id}: {msg}")
            return f"BLOCKED: {msg}"
        self.router.candidate = candidate
        self.router.percent = 1                         # start at 1%
        self.history.append(f"CANARY 1% → {candidate.id} ({msg})")
        return f"CANARY 1% → {candidate.id}"

    def ramp(self, new_percent: int) -> str:
        if not self.router.candidate:
            return "no candidate to ramp"
        self.router.percent = new_percent
        self.history.append(f"RAMP {new_percent}% → {self.router.candidate.id}")
        return f"RAMP {new_percent}%"

    def promote(self) -> str:
        if not self.router.candidate:
            return "no candidate"
        old = self.router.stable.id
        self.router.stable = self.router.candidate
        self.router.candidate = None
        self.router.percent = 0
        self.history.append(f"PROMOTE → {self.router.stable.id} (was {old})")
        return f"PROMOTE → {self.router.stable.id}"

    def rollback(self) -> str:
        # Cheapest, fastest action in the system. MUST be one call.
        if not self.router.candidate:
            return "nothing to roll back"
        cid = self.router.candidate.id
        self.router.candidate = None
        self.router.percent = 0
        self.history.append(f"ROLLBACK ← {cid}")
        return f"ROLLBACK ← {cid}"


# ============================================================================
# 6) DEMO
# ============================================================================

def main() -> None:
    reg = PromptRegistry()
    p1 = reg.publish("system", "You are a helpful agent.")
    p2 = reg.publish("system", "You are a helpful agent. Be concise.")

    rel_v1 = Release(id="rel-1", prompt=p1, model="gpt-4o-2025-11-20",
                      tool_versions=(("search", "1.0.0"),), eval_set_version=1)
    rel_v2 = Release(id="rel-2", prompt=p2, model="gpt-4o-2025-11-20",
                      tool_versions=(("search", "1.0.0"),), eval_set_version=1)

    router = CanaryRouter(stable=rel_v1)
    deployer = Deployer(router=router)
    gate = EvalGate(baseline=0.85)

    # Fake eval: candidate scores 0.88 (better) → passes gate.
    def eval_fn(r: Release) -> EvalReport:
        return EvalReport(score=0.88 if r.id == "rel-2" else 0.85, passed=88, total=100)

    print(deployer.stage(rel_v2, gate, eval_fn))
    print(deployer.ramp(10))
    print(deployer.ramp(50))

    # Sticky routing: same user always lands on the same release.
    for uid in ["alice", "bob", "carol", "dave"]:
        print(f"  {uid} →", router.route(uid).id)

    print(deployer.promote())

    # Now imagine a bad release; gate blocks it.
    rel_v3_bad = Release(id="rel-3", prompt=reg.publish("system", "Bad prompt"),
                          model="gpt-4o-2025-11-20",
                          tool_versions=(("search", "1.0.0"),), eval_set_version=1)
    bad_eval = lambda r: EvalReport(score=0.70, passed=70, total=100)
    print(deployer.stage(rel_v3_bad, gate, bad_eval))

    print("\nAUDIT TRAIL:")
    for line in deployer.history:
        print("  -", line)


if __name__ == "__main__":
    main()


"""
================================================================================
PART C — PITFALLS & ANTI-PATTERNS
================================================================================
❌ Pinning a moving model alias (`gpt-4o`) instead of a dated snapshot.
   Quality silently shifts on the provider's schedule, not yours.
❌ Editing prompts in code with no version → no rollback, no audit.
❌ Canarying without an eval gate → you canary a known-broken release.
❌ Eval set "drift": editing the eval to match the new model's behavior.
   Now eval score is meaningless. Version your eval set too.
❌ A/B flipping per-request (not sticky per user) → users see contradictory
   answers within one session.
❌ Rollback that requires a deploy. Must be a flag flip / config push.

================================================================================
PRODUCTION CHECKLIST
================================================================================
[ ] Model version is a DATED snapshot in prod config.
[ ] Every prompt is in a registry with version + checksum.
[ ] Releases are immutable bundles (prompt+model+tools+eval set).
[ ] Eval gate blocks promotion on regression vs baseline.
[ ] Canary is sticky per user_id, not per request.
[ ] Shadow traffic compares candidate to stable on real prompts.
[ ] Rollback is a single config flip; tested in a fire-drill quarterly.
[ ] Every served request logs (release_id, prompt_version, model_snapshot).

================================================================================
FURTHER READING
================================================================================
- LangSmith Hub / Langfuse Prompts docs
- promptfoo, DeepEval CI integrations
- LaunchDarkly experimentation guide
- Anthropic / OpenAI model deprecation policies
"""
