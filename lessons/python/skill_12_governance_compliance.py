"""
================================================================================
SKILL 12 — GOVERNANCE, PRIVACY & COMPLIANCE
================================================================================

ONE-LINE DEFINITION
-------------------
Governance turns "we're trying to be safe" into a paper trail: classified
risk, recorded data flows, audit logs, and the legal hooks that GDPR / EU AI
Act / Colorado AI Act require — built in, not bolted on.


PART A — THEORY
================================================================================

THE 2026 LEGAL LANDSCAPE
------------------------
- EU AI ACT: high-risk obligations enforceable from August 2026. Requires
  risk classification, data governance, human oversight, technical docs,
  model cards, post-market monitoring.
- COLORADO AI ACT (Feb 2026 effective): consequential decisions need impact
  assessments + consumer notice + appeal path.
- GDPR / CCPA: right to access, erasure, portability, and explanation.
- NIST AI RMF: voluntary US framework; the de-facto checklist most US firms
  use to demonstrate "reasonable diligence".

You will be asked, in due-diligence questionnaires, to produce:
  1. A RISK CLASSIFICATION for each agent use case.
  2. A DATA INVENTORY: what PII flows in, where it's stored, for how long.
  3. AUDIT LOGS for every decision affecting a user.
  4. A MODEL CARD for each LLM in the pipeline.
  5. A `forget(user)` and `export(user)` endpoint that actually works.

If any of these is missing, you fail the audit. Build them as code, not docs.


THE FOUR-LEVEL RISK CLASSIFIER (EU AI ACT-INSPIRED)
---------------------------------------------------
   PROHIBITED   — social scoring, manipulation; do not build.
   HIGH         — credit, hiring, healthcare, law enforcement; full controls.
   LIMITED      — chatbots, content gen; transparency notice required.
   MINIMAL      — productivity assistants; free-form, log only.

Map every endpoint of your agent to one tier; the tier dictates the controls.


THE AUDIT LOG SHAPE (NON-NEGOTIABLE)
------------------------------------
   {
     "decision_id":   uuid,
     "user_id":       hashed,
     "ts":            iso8601,
     "release_id":    "rel-42",          # ties back to Skill 11
     "risk_tier":     "HIGH",
     "input_summary": "<redacted>",      # NOT raw input
     "decision":      "approve_loan",
     "rationale":     "credit_score >= 720 AND DTI < 0.4",
     "human_review":  null | reviewer_id,
     "appeal_url":    "https://…",
   }

Append-only. Encrypted at rest. Retained per local law.


PART B — PRACTICAL APPLICATIONS
================================================================================

WHAT TRIGGERS WHICH OBLIGATIONS
-------------------------------
- AGENT TAKES IRREVERSIBLE ACTION (payment, account change, public post)
    → audit log + cancel UX + appeal path.
- AGENT MAKES CONSEQUENTIAL DECISION (eligibility, scoring, ranking)
    → impact assessment + consumer notice (Colorado).
- AGENT PROCESSES SPECIAL-CATEGORY DATA (health, biometrics)
    → DPIA + data minimization + heightened access control.
- AGENT INTERACTS WITH MINORS
    → COPPA / age-gating; default to MINIMAL features.

VENDOR LANDSCAPE (Apr 2026)
---------------------------
- Audit storage:   AWS QLDB, Google Cloud BigQuery (immutable views),
                   Azure Immutable Blob, Hyperledger Besu.
- Privacy tooling: OneTrust, Ketch, Transcend (DSAR automation).
- Model cards:     Hugging Face `modelcard`, Google Model Card Toolkit.
- Policy engines:  Open Policy Agent (OPA), Cedar (AWS).
- Secrets / KMS:   HashiCorp Vault, AWS KMS, GCP KMS.

WHAT TO BUILD FIRST
-------------------
1. RISK_TIER on every endpoint (literal field in your agent config).
2. `audit_log()` call wrapping every consequential decision.
3. `forget_user()` and `export_user()` endpoints (also Skill 9).
4. A model card committed for each model you depend on.
5. THEN consider OPA-style policy decisioning.


CODE WALKTHROUGH BELOW
----------------------
We implement, with stdlib only:
  1) `RiskTier` enum + `classify(use_case)`.
  2) `AuditLog` — append-only with hash-chain (tamper-evident).
  3) `PolicyEngine` — declarative rules per tier; blocks or requires review.
  4) `ModelCard` dataclass + a sample.
  5) `governed_call(...)` — the wrapper every agent path goes through.
"""

from __future__ import annotations
import hashlib, json, time, uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable


# ============================================================================
# 1) RISK CLASSIFICATION — assign at the ENDPOINT level, not per request.
# ============================================================================

class RiskTier(str, Enum):
    PROHIBITED = "PROHIBITED"
    HIGH       = "HIGH"
    LIMITED    = "LIMITED"
    MINIMAL    = "MINIMAL"


def classify(use_case: str) -> RiskTier:
    """Toy classifier. In production this lives in your governance registry."""
    uc = use_case.lower()
    if any(w in uc for w in ("social_score", "manipulate", "subliminal")):
        return RiskTier.PROHIBITED
    if any(w in uc for w in ("loan", "credit", "hire", "diagnos", "sentenc")):
        return RiskTier.HIGH
    if any(w in uc for w in ("chat", "summari", "draft", "translate")):
        return RiskTier.LIMITED
    return RiskTier.MINIMAL


# ============================================================================
# 2) AUDIT LOG — append-only, hash-chained for tamper evidence.
#    Real prod: ship to QLDB/immutable blob with KMS encryption.
# ============================================================================

@dataclass
class AuditEntry:
    decision_id: str
    user_id_hash: str
    ts: str
    release_id: str
    risk_tier: str
    input_summary: str
    decision: str
    rationale: str
    human_review: str | None
    appeal_url: str | None
    prev_hash: str
    this_hash: str = ""

    def compute_hash(self) -> str:
        body = json.dumps({k: v for k, v in self.__dict__.items() if k != "this_hash"},
                          sort_keys=True)
        return hashlib.sha256(body.encode()).hexdigest()


class AuditLog:
    def __init__(self):
        self._entries: list[AuditEntry] = []

    def append(self, entry: AuditEntry) -> AuditEntry:
        entry.prev_hash = self._entries[-1].this_hash if self._entries else "GENESIS"
        entry.this_hash = entry.compute_hash()
        self._entries.append(entry)
        return entry

    def verify(self) -> bool:
        prev = "GENESIS"
        for e in self._entries:
            if e.prev_hash != prev:
                return False
            if e.this_hash != e.compute_hash():
                return False
            prev = e.this_hash
        return True

    def for_user(self, user_id_hash: str) -> list[AuditEntry]:
        return [e for e in self._entries if e.user_id_hash == user_id_hash]


def hash_user(user_id: str) -> str:
    return hashlib.sha256(("salt:" + user_id).encode()).hexdigest()[:16]


# ============================================================================
# 3) POLICY ENGINE — declarative tier rules. Blocks PROHIBITED; requires
#    human review for HIGH; transparency notice for LIMITED.
# ============================================================================

@dataclass
class PolicyDecision:
    allow: bool
    requires_human_review: bool = False
    requires_disclosure: bool = False
    reason: str = ""

class PolicyEngine:
    def evaluate(self, tier: RiskTier) -> PolicyDecision:
        if tier == RiskTier.PROHIBITED:
            return PolicyDecision(allow=False, reason="prohibited use case")
        if tier == RiskTier.HIGH:
            return PolicyDecision(allow=True, requires_human_review=True,
                                  requires_disclosure=True, reason="high-risk: human in loop")
        if tier == RiskTier.LIMITED:
            return PolicyDecision(allow=True, requires_disclosure=True,
                                  reason="limited-risk: AI disclosure required")
        return PolicyDecision(allow=True, reason="minimal-risk")


# ============================================================================
# 4) MODEL CARD — required artifact; ship one PER model you depend on.
# ============================================================================

@dataclass
class ModelCard:
    model_id: str               # "gpt-4o-2025-11-20"
    provider: str
    intended_uses: list[str]
    out_of_scope: list[str]
    training_data_summary: str
    known_limitations: list[str]
    eval_metrics: dict[str, float]
    contact: str


SAMPLE_CARD = ModelCard(
    model_id="cheap-7b",
    provider="ExampleCorp",
    intended_uses=["chat", "summarization"],
    out_of_scope=["medical advice", "legal advice", "credit decisions"],
    training_data_summary="Public web text (CommonCrawl-2024-Q4) + licensed code.",
    known_limitations=["English-biased", "post-cutoff knowledge gap",
                        "occasional factual errors on niche topics"],
    eval_metrics={"mmlu": 0.62, "truthfulqa": 0.41},
    contact="responsibility@example.com",
)


# ============================================================================
# 5) GOVERNED CALL — the wrapper EVERY agent path goes through. Enforces
#    tier policy, optionally suspends for human review, writes an audit row.
# ============================================================================

@dataclass
class GovernedRequest:
    user_id: str
    use_case: str
    input_summary: str
    release_id: str

@dataclass
class GovernedResponse:
    allowed: bool
    decision_id: str
    decision: str
    disclosure: str | None
    needs_review: bool

def governed_call(
        req: GovernedRequest,
        agent_fn: Callable[[GovernedRequest], tuple[str, str]],   # (decision, rationale)
        policy: PolicyEngine,
        audit: AuditLog,
        approve: Callable[[GovernedRequest], bool] | None = None,
) -> GovernedResponse:
    tier = classify(req.use_case)
    pd = policy.evaluate(tier)

    decision_id = str(uuid.uuid4())
    user_hash = hash_user(req.user_id)

    if not pd.allow:
        audit.append(AuditEntry(
            decision_id=decision_id, user_id_hash=user_hash,
            ts=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            release_id=req.release_id, risk_tier=tier.value,
            input_summary=req.input_summary,
            decision="REFUSED", rationale=pd.reason,
            human_review=None, appeal_url="https://example.com/appeal",
            prev_hash=""))
        return GovernedResponse(allowed=False, decision_id=decision_id,
                                decision="REFUSED", disclosure=pd.reason,
                                needs_review=False)

    reviewer = None
    if pd.requires_human_review:
        if not approve or not approve(req):
            decision, rationale = "ESCALATED", "awaiting human reviewer"
        else:
            reviewer = "reviewer-1"
            decision, rationale = agent_fn(req)
    else:
        decision, rationale = agent_fn(req)

    audit.append(AuditEntry(
        decision_id=decision_id, user_id_hash=user_hash,
        ts=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        release_id=req.release_id, risk_tier=tier.value,
        input_summary=req.input_summary,
        decision=decision, rationale=rationale,
        human_review=reviewer,
        appeal_url="https://example.com/appeal" if tier == RiskTier.HIGH else None,
        prev_hash=""))

    disclosure = "🤖 You are interacting with an AI." if pd.requires_disclosure else None
    return GovernedResponse(allowed=True, decision_id=decision_id,
                            decision=decision, disclosure=disclosure,
                            needs_review=pd.requires_human_review)


# ============================================================================
# 6) DEMO
# ============================================================================

def main() -> None:
    audit  = AuditLog()
    policy = PolicyEngine()

    def fake_agent(req: GovernedRequest) -> tuple[str, str]:
        return "approve", f"matched policy for {req.use_case}"

    print("MINIMAL  →", governed_call(
        GovernedRequest("u1", "summarize_email", "<redacted>", "rel-1"),
        fake_agent, policy, audit))

    print("LIMITED  →", governed_call(
        GovernedRequest("u2", "chat_support", "<redacted>", "rel-1"),
        fake_agent, policy, audit))

    print("HIGH no-review  →", governed_call(
        GovernedRequest("u3", "loan_decision", "<redacted>", "rel-1"),
        fake_agent, policy, audit))

    print("HIGH approved   →", governed_call(
        GovernedRequest("u3", "loan_decision", "<redacted>", "rel-1"),
        fake_agent, policy, audit, approve=lambda r: True))

    print("PROHIBITED      →", governed_call(
        GovernedRequest("u4", "social_score_citizen", "<redacted>", "rel-1"),
        fake_agent, policy, audit))

    print("\nAudit chain valid?", audit.verify())
    print("Audit entries:", len(audit._entries))
    print("\nModel card sample (truncated):")
    print(f"  {SAMPLE_CARD.model_id} | {SAMPLE_CARD.provider}")
    print(f"  out_of_scope={SAMPLE_CARD.out_of_scope}")


if __name__ == "__main__":
    main()


"""
================================================================================
PART C — PITFALLS & ANTI-PATTERNS
================================================================================
❌ Treating governance as a doc folder. If it's not in code paths, it didn't
   happen at audit time.
❌ Logging raw user input (now your audit log is a PII leak). Summarize +
   redact at write time.
❌ Mutable audit logs. Use append-only storage with hash chaining or vendor
   immutability (QLDB / immutable blob).
❌ One risk tier for the whole app. Tiers are PER use case / per endpoint.
❌ No appeal path on HIGH-risk decisions. Required by Colorado AI Act and
   EU AI Act for affected persons.
❌ Model cards copied from upstream and never reviewed. Card MUST reflect
   YOUR fine-tune / YOUR system prompt / YOUR eval results.

================================================================================
PRODUCTION CHECKLIST
================================================================================
[ ] Every endpoint has a documented RiskTier.
[ ] Audit log is append-only, hash-chained or vendor-immutable.
[ ] Audit entries store summaries, not raw inputs.
[ ] HIGH-risk decisions require human review and provide an appeal URL.
[ ] LIMITED-risk responses include an "AI disclosure" notice to users.
[ ] forget(user) + export(user) endpoints exist and are CI-tested (Skill 9).
[ ] Model cards committed and reviewed for every dependency model.
[ ] Data inventory (what PII flows where, retained how long) is current.
[ ] Annual access review of audit log readers.
[ ] Quarterly fire drill: produce a user's full data export in <30 days.

================================================================================
FURTHER READING
================================================================================
- EU AI Act: official text + "high-risk" Annex III
- NIST AI Risk Management Framework (AI RMF 1.0 + Generative AI Profile)
- Colorado AI Act (CO SB24-205)
- "Model Cards for Model Reporting" (Mitchell et al., 2019)
- Open Policy Agent (OPA) docs; AWS Cedar policy language
"""
