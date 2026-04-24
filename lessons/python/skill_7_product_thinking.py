"""
================================================================================
SKILL 7 — PRODUCT THINKING
================================================================================

ONE-LINE DEFINITION
-------------------
Product thinking for AI agents is designing the agent's BEHAVIOR — not just
its capabilities — so that users TRUST it enough to keep using it.


PART A — THEORY
================================================================================

THE TRUST EQUATION
------------------
A correct agent that users don't trust gets abandoned. A trustworthy-feeling
agent that occasionally apologizes survives. Trust is the actual product
metric you're optimizing — not accuracy, not latency, not cost.

Trust comes from THREE things, in order:
  1. PREDICTABILITY — the agent behaves consistently across similar inputs.
  2. TRANSPARENCY — the user can see what the agent did and why.
  3. CONTROL — the user can intervene before irreversible actions.

Most "the AI is bad" feedback is a failure of (2) or (3), not (1).


THE THREE-OUTCOME RULE
----------------------
A naive agent always answers. A good agent has THREE outcomes:

  ANSWER   — confident enough; sourced; not too risky. Just respond.
  ASK      — not enough information; ask ONE specific clarifying question.
  ESCALATE — too risky regardless of confidence; hand to a human.

This is a discipline more than a feature. Hard-coded as an enum it forces
every code path to make the choice explicit. "Always answer" is the
default failure mode of agents and the root cause of most user
disappointment.


CONFIDENCE AS A FIRST-CLASS OUTPUT
----------------------------------
Even a rough confidence number unlocks two huge benefits:
  - The agent can ROUTE on it (low → ask, high → answer).
  - The UI can SHOW it ("I'm 60% sure" — users calibrate themselves).

Where does confidence come from? Best-to-worst options:
  - Direct probability from the model (some APIs expose logprobs).
  - Self-consistency: sample N times, measure agreement.
  - LLM self-report ("rate your confidence 1-5") — works surprisingly
    well when calibrated against ground truth.
  - Heuristic: did retrieval return strong matches? did all required
    fields fill? Combine into a 0-1 score.

Calibrate: plot stated confidence vs actual accuracy on your eval set.
Adjust the prompt until they line up. An over-confident model is worse
than no confidence signal.


PROVENANCE NEXT TO CLAIMS
-------------------------
Show sources INLINE with the claim, not in a footer. Users build trust
when they can verify; they lose trust silently when they cannot. The
mechanic also disciplines the model: if the prompt requires citing
sources, the model is less likely to invent claims it cannot ground.


PREVIEW IRREVERSIBLE ACTIONS
----------------------------
"About to do X — confirm?" beats silent execution every time. This is the
UX layer of Skill 5's permission boundaries:
  - DIFF view for changes ("from $X to $Y").
  - REASON shown alongside the action ("because the user asked to…").
  - CANCEL is at least as prominent as CONFIRM.

For irreversible actions on someone else's behalf (charge, delete, send
public message), require an extra confirmation channel.


THE METRIC YOU SHOULD ACTUALLY TRACK
------------------------------------
Forget thumbs-up/down — they're noisy and biased toward the loudest users.
The real "did the user trust the answer?" signal is:

  % of sessions where the user re-asks the same thing within 5 minutes.

This catches "I didn't believe the answer so I'm trying again". It's
implicit, unbiased, and tracks closely with NPS for AI features.


GRACEFUL FAILURE
----------------
When the agent CAN'T do the thing, the message matters as much as the
fact. Bad: "I cannot help with that". Good: "I can't process refunds
over $500 directly — I've started a ticket and a teammate will reply
within 2 hours". The difference is showing PROGRESS instead of a wall.


PART B — PRACTICAL APPLICATIONS
================================================================================

REAL-WORLD UX PATTERNS WORTH STEALING
-------------------------------------
- Perplexity: every claim has a [1] [2] citation linking to the source
  document. The whole product is built on provenance UX.
- GitHub Copilot: code suggestions are previewed inline; you must accept.
  No silent edits.
- Cursor's "agent mode": shows a TODO list before executing; user can
  reorder or remove steps.
- Linear's AI: drafts the issue, doesn't create it. User edits, then
  clicks Create.
- Stripe Sigma assistant: shows the SQL it's about to run before running.
- Klarna's customer support agent: hands off to humans automatically when
  topic = chargeback or fraud.

Pattern across all of these: the AI does the work; the human commits the
result. Adoption is much higher than systems that auto-commit.


WHAT TO MEASURE IN PRODUCTION
-----------------------------
- ASK rate: % of sessions where the agent asked a clarifying question.
  Too low = agent guesses too much; too high = annoying.
- ESCALATION rate: % handed to humans. Should match the difficulty of
  cases your model can't handle.
- RE-ASK rate (the trust signal above).
- TIME-TO-RESOLUTION: end-to-end, including escalations.
- ABANDON rate: user closed the session before resolution.

These are the dials you'll be tuning forever. A/B test prompt changes
against THESE metrics, not against accuracy alone.


HONESTY ABOUT LIMITATIONS
-------------------------
Tell users what the agent CAN'T do, up front:
  - "I can answer questions about your account and orders. For billing
    disputes, I'll connect you with a person."
This sets expectations, reduces the ASK rate, and dramatically reduces
the abandon rate. Counter-intuitive but proven.


CODE WALKTHROUGH BELOW
----------------------
We model the three-outcome decision as an explicit policy function. The
policy itself is short — that's the point. The discipline is putting
EVERY response through it.
================================================================================
"""

from __future__ import annotations
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


# ============================================================================
# THE THREE OUTCOMES
# ----------------------------------------------------------------------------
# Modeling outcomes as an enum forces every code path to be explicit. In
# Python 3.10+, you can use `match` to exhaustively dispatch on it.
# ============================================================================
class Decision(Enum):
    ANSWER = "answer"
    ASK = "ask_for_clarification"
    ESCALATE = "escalate_to_human"


# ============================================================================
# THE REPLY OBJECT
# ----------------------------------------------------------------------------
# A rich reply, not a string. Each field maps to a UX affordance:
#   confidence        → badge / colour
#   sources           → inline footnote links
#   completed_actions → "already did" panel (transparency)
#   pending_actions   → "about to do" panel with a Cancel button
#   escalation_payload→ packet handed to the human reviewer
# ============================================================================
@dataclass
class AgentReply:
    decision: Decision
    text: str
    confidence: float                                # 0.0 - 1.0
    sources: list[str] = field(default_factory=list)
    pending_actions: list[str] = field(default_factory=list)
    completed_actions: list[str] = field(default_factory=list)
    escalation_payload: Optional[dict] = None


# ============================================================================
# POLICY — the heart of product thinking
# ----------------------------------------------------------------------------
# Three checks, in PRIORITY order. Order matters: a high-confidence refund
# request still escalates, because the topic is high-risk regardless of
# how sure the model claims to be.
# ============================================================================
LOW_CONFIDENCE = 0.55
HIGH_RISK_TOPICS = {"refund", "medical", "legal", "delete"}


def decide(
    question: str,
    draft: str,
    confidence: float,
    sources: list[str],
) -> AgentReply:
    # (1) High-risk topic — escalate. Even if "sure", we don't act unilaterally.
    # The cost of waiting 5 minutes for a human << the cost of a wrong refund.
    if any(t in question.lower() for t in HIGH_RISK_TOPICS):
        return AgentReply(
            decision=Decision.ESCALATE,
            text=("I can help start this, but a teammate needs to confirm. "
                  "I've shared the details with them — you'll hear back shortly."),
            confidence=confidence,
            sources=sources,
            escalation_payload={
                "question": question,
                "draft": draft,
                "sources": sources,
            },
        )

    # (2) Low confidence or no sources — ask, don't guess.
    # Confident wrong answers destroy trust faster than questions annoy.
    if confidence < LOW_CONFIDENCE or not sources:
        return AgentReply(
            decision=Decision.ASK,
            text=("I'm not sure I have enough to answer well. "
                  "Could you tell me [the specific missing detail]?"),
            confidence=confidence,
        )

    # (3) Confident + sourced — answer.
    return AgentReply(
        decision=Decision.ANSWER,
        text=draft,
        confidence=confidence,
        sources=sources,
    )


# ============================================================================
# RENDERING — turning the decision into UX
# ----------------------------------------------------------------------------
# Every field of AgentReply maps to a visible part of the response. The
# user shouldn't have to guess what the agent did or didn't do.
# ============================================================================
def render(reply: AgentReply) -> str:
    badge = {
        Decision.ANSWER:   "✓ ANSWER",
        Decision.ASK:      "? CLARIFY",
        Decision.ESCALATE: "→ HUMAN",
    }[reply.decision]

    lines = [
        f"{badge}  (confidence={reply.confidence:.0%})",
        reply.text,
    ]
    if reply.sources:
        lines.append("Sources: " + ", ".join(reply.sources))
    if reply.completed_actions:
        lines.append("Already did: " + ", ".join(reply.completed_actions))
    if reply.pending_actions:
        lines.append("About to do: " + ", ".join(reply.pending_actions))
    return "\n".join(lines)


# ============================================================================
# DEMO — three scenarios that exercise the policy
# ============================================================================
if __name__ == "__main__":
    # 1) Easy, sourced, confident → ANSWER
    print(render(decide(
        question="What are your business hours?",
        draft="We're open 9am-6pm Mon-Fri.",
        confidence=0.92,
        sources=["faq#hours"],
    )))
    print("---")

    # 2) Vague, no sources → ASK
    print(render(decide(
        question="Why was my order late?",
        draft="Probably weather.",
        confidence=0.30,
        sources=[],
    )))
    print("---")

    # 3) High-risk topic — even confident → ESCALATE
    print(render(decide(
        question="I want a refund on order #4421.",
        draft="Refund issued.",
        confidence=0.88,
        sources=["order#4421"],
    )))


# ============================================================================
# PART C — PITFALLS & ANTI-PATTERNS
# ============================================================================
# ❌  Always answering. → The agent confidently fabricates when uncertain.
# ❌  Surfacing confidence without calibrating it. → Users learn to ignore
#       the badge if it doesn't track reality.
# ❌  Citations that don't link to the source. → Decorative, not verifiable.
# ❌  Silent execution of irreversible actions. → One bad call destroys
#       trust permanently.
# ❌  "I cannot help with that" with no next step. → Dead-end UX.
# ❌  Optimizing only for accuracy. → Misses re-ask rate, abandon rate,
#       escalation rate — the actual product metrics.
# ❌  Treating thumbs-down as the eval signal. → Biased and noisy.
# ❌  Generic clarifying questions ("could you tell me more?"). → Annoying.
#       Be specific about what's missing.
#
# PRODUCTION CHECKLIST
# --------------------
# [ ] Every reply runs through a three-outcome policy.
# [ ] Confidence is calibrated against ground truth on the eval set.
# [ ] Sources are shown inline with the claim, not in a footer.
# [ ] HIGH-risk topics ALWAYS escalate, regardless of confidence.
# [ ] Irreversible actions show a preview + explicit confirm.
# [ ] Cancel is at least as prominent as Confirm.
# [ ] Re-ask rate, ask rate, escalation rate, abandon rate all dashboarded.
# [ ] "Limitations" message shown at session start.
# [ ] Escalation hand-off includes full context for the human.
#
# FURTHER READING
# ---------------
# - Apple's Human Interface Guidelines for Generative AI (2024).
# - Microsoft's "HAX Toolkit" — Human-AI Interaction guidelines.
# - "Designing Web APIs" applies surprisingly well to designing tools.
# - Linear's blog on their AI features — practical UX writing for agents.
# ============================================================================
