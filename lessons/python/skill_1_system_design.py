"""
================================================================================
SKILL 1 — SYSTEM DESIGN FOR AI AGENTS
================================================================================

ONE-LINE DEFINITION
-------------------
System design for an AI agent is the *separation* of decision-making (the LLM)
from execution (your code), with explicit interfaces between them.


PART A — THEORY
================================================================================

WHY THIS SKILL EXISTS
---------------------
A naive agent is "one giant prompt that does everything". It works in demos
because demos are short, single-turn, and forgiving. It fails in production
because production is long, multi-turn, and unforgiving:

  - The LLM "forgets" what it said 3 turns ago (context window pressure).
  - One step's bad output silently corrupts the next step's input.
  - You have no way to tell which of 7 things went wrong on a failed request.
  - Every retry replays ALL prior steps, multiplying cost.
  - You cannot test any one piece in isolation — there ARE no pieces.

The fix is not "a better prompt". It is ARCHITECTURE: turn the monolith into
named components with crisp contracts between them.


THE FOUR-PART MENTAL MODEL
--------------------------
Every production agent decomposes into the same four roles. Memorize this:

   ┌─────────────────────────────────────────────────────────────┐
   │  PLANNER   — the LLM. Decides "what should happen next?"    │
   │  TOOLS     — pure functions. Do work in the real world.     │
   │  MEMORY    — external storage. Survives across steps & runs.│
   │  ORCHESTRATOR — your code. Routes, enforces budgets, logs.  │
   └─────────────────────────────────────────────────────────────┘

The LLM is the *only* non-deterministic part. Every other component is
ordinary software you can unit-test, log, and replace. This is the single
biggest unlock when you move from prototype to product: the surface area
of "AI weirdness" shrinks to one function.


THE LOOP, STEP BY STEP
----------------------
   1. User message arrives. Orchestrator wraps it with system prompt + memory.
   2. Planner (LLM) returns a structured action: "call tool X with args {…}".
   3. Orchestrator validates args (Skill 2), runs tool, captures result.
   4. Result is stored in memory and added to the next prompt.
   5. Repeat until planner returns a "final" action — or budget runs out.

Two safety rails on this loop are non-negotiable:
  - STEP BUDGET: hard cap on iterations. Prevents the #1 production incident:
    a confused agent looping forever, burning $$ and rate limits.
  - TIMEOUT: hard cap on wall-clock time. Same idea, different axis.


SUB-AGENTS — WHEN AND WHY
-------------------------
A sub-agent is an agent invoked by another agent for a focused subtask
(summarize, classify, extract). Two reasons to reach for one:

  1. CONTEXT ISOLATION. The sub-agent sees only the data it needs. The
     parent's prompt stays small AND the sub-agent can't be hijacked by
     instructions that drifted in from earlier turns.
  2. SPECIALIZATION. Different model (cheaper for simple tasks), different
     tools, different system prompt, different temperature.

Anti-pattern: "sub-agent for everything". Sub-agents add latency and
coordination cost. Use them when context isolation BUYS you something.


WHEN THIS DESIGN BREAKS DOWN
----------------------------
The sync loop in this lesson is right for ~95% of agents. You outgrow it when:
  - Steps must run in PARALLEL (call 5 APIs at once, wait for all).
  - Workflow must be DURABLE (resume after a crash, hours later).
  - Multiple agents must COORDINATE (handoffs with shared state).
At that point graduate to a workflow engine: LangGraph, Temporal, AWS Step
Functions, or Google's Vertex AI Agent Builder.


PART B — PRACTICAL APPLICATIONS
================================================================================

WHERE YOU SEE THIS PATTERN IN THE REAL WORLD
--------------------------------------------
- GitHub Copilot Workspace: planner decomposes a feature request into edit
  steps; each edit is a "tool call" against the file system.
- Cursor / Claude Code: planner picks among {read_file, edit_file, run_test,
  search_web}; orchestrator enforces a step budget per task.
- Customer support agents (Intercom Fin, Zendesk AI): planner picks among
  {search_kb, lookup_order, escalate_to_human}; memory holds conversation
  state across days.
- Trading research agents (BloombergGPT-style): planner orchestrates
  retrieve_news → run_sql → summarize_results; sub-agents do per-ticker
  analysis in parallel.
- DevOps copilots (PagerDuty AIOps): planner consumes alerts, calls
  runbook tools, escalates to humans on low confidence.

DESIGN DECISIONS YOU WILL ACTUALLY MAKE
---------------------------------------
1. "Should the LLM see the raw API response, or a summary?"
   → Default to a summary. Raw responses bloat context and leak fields the
     model doesn't need. Summarize in code (deterministic) or via a tiny
     sub-agent.

2. "How many tools should I expose at once?"
   → Empirically: tool-selection accuracy starts dropping past ~15 tools in
     the prompt. If you have more, GROUP them: a top-level planner picks a
     CATEGORY, then a sub-agent picks the specific tool.

3. "Should memory be the whole conversation, or a curated subset?"
   → Curated. Always. Keep a short rolling buffer of the last N turns plus
     a "facts extracted so far" struct that you update every turn. Sending
     the entire chat history is expensive and degrades quality.

4. "Where do I put business rules — in the prompt or in code?"
   → IN CODE, always, when the rule is deterministic. ("Refunds over $500
     require manager approval" is a code check, not a prompt instruction.)
     Prompts for fuzzy/judgment calls; code for hard rules.


CODE WALKTHROUGH BELOW
----------------------
The code that follows IMPLEMENTS this architecture with a hand-coded
"planner" instead of a real LLM, so you can see the orchestration without
needing an API key. To upgrade to a real LLM, replace ONE function (planner).
================================================================================
"""

from __future__ import annotations              # postponed type evaluation
from dataclasses import dataclass, field
from typing import Callable, Any


# ============================================================================
# 1) MEMORY
# ----------------------------------------------------------------------------
# Why a dedicated class instead of a dict?
#   - Encapsulates the storage choice. Tomorrow you swap to Redis; the
#     orchestrator code does not change a single line.
#   - Gives you a place to hang policies later: TTL, size limits, encryption,
#     PII redaction on write, audit logging on read.
#
# Real-world note: production agents usually run TWO memory tiers:
#   - SHORT-TERM (this conversation): in-process dict or Redis.
#   - LONG-TERM (across conversations): vector DB of past interactions, used
#     to retrieve relevant context for the current question (Skill 3).
# ============================================================================
class Memory:
    def __init__(self) -> None:
        self._store: dict[str, Any] = {}

    def get(self, key: str) -> Any:
        return self._store.get(key)

    def put(self, key: str, value: Any) -> None:
        self._store[key] = value


# ============================================================================
# 2) TOOLS
# ----------------------------------------------------------------------------
# A tool is the agent's interface to the outside world. Anything with a
# side effect (DB write, API call, file change) belongs in a tool, NEVER in
# the planner. Why? Because the planner is non-deterministic; tools must
# remain testable in isolation.
#
# Three properties of a good tool:
#   - NARROW SCOPE: one verb, one noun. "create_invoice" not "do_invoicing".
#   - TYPED INPUT/OUTPUT: schema-validated (Skill 2).
#   - IDEMPOTENT WHEN POSSIBLE: safe to retry (Skill 4).
# ============================================================================
@dataclass
class Tool:
    name: str
    description: str               # the LLM reads this to decide when to call it
    fn: Callable[..., Any]


def get_weather(city: str) -> str:
    """Stand-in for httpx.get(weather_api, params={'city': city})."""
    return f"{city}: 22°C, sunny"


def add_numbers(a: int, b: int) -> int:
    """Trivial example to show: not every tool calls a remote API."""
    return a + b


# ============================================================================
# 3) SUB-AGENT
# ----------------------------------------------------------------------------
# Sub-agents are recursive composition. The outer agent invokes the inner
# agent the same way it invokes a tool. The inner agent has its own (small)
# context, its own (possibly cheaper) model, its own tools.
#
# Practical example: a "research" agent invokes a "summarize" sub-agent for
# each retrieved document. The summaries — not the full documents — go into
# the research agent's context. Result: 10x less tokens, similar quality.
# ============================================================================
def summarizer_subagent(text: str) -> str:
    # In production: call an LLM with prompt = "Summarize: {text}"
    # Here we deterministically truncate so the lesson runs offline.
    return f"SUMMARY({len(text)} chars): {text[:40]}..."


# ============================================================================
# 4) PLANNER (stand-in for the LLM)
# ----------------------------------------------------------------------------
# The CONTRACT of a planner: given the user input + memory + tool catalog,
# return a structured Action. The orchestrator interprets the Action.
#
# In production this function:
#   1. Builds a prompt: system instructions + tool schemas + memory + user msg.
#   2. Calls the LLM with `tool_choice="auto"` (OpenAI) or equivalent.
#   3. Parses the response into Action(...) — Pydantic does this in one line.
#
# We hand-code it here so the structure is visible. NOTE the type: Action is
# a *discriminated union*. In a typed codebase use `sealed`/`Union` so the
# compiler forces you to handle every kind.
# ============================================================================
@dataclass
class Action:
    kind: str                                   # "tool" | "subagent" | "final"
    name: str = ""
    args: dict = field(default_factory=dict)
    payload: str = ""


def planner(user_input: str, memory: Memory) -> list[Action]:
    """Returns a sequence of actions. A real LLM-driven planner usually
    returns ONE action and is invoked in a loop after each tool result."""
    if "weather" in user_input:
        return [
            Action("tool", "get_weather", {"city": "Paris"}),
            Action("subagent", "summarizer"),       # context-isolated summary
            Action("final"),
        ]
    return [Action("tool", "add_numbers", {"a": 2, "b": 3}), Action("final")]


# ============================================================================
# 5) ORCHESTRATOR
# ----------------------------------------------------------------------------
# The brain stem of the agent. Notice what it does NOT do: it never makes
# decisions about *what* to do. That's the planner's job. The orchestrator
# just routes.
#
# The two lines that prevent 80% of production incidents:
#   - `if step >= self.max_steps`: cap iterations.
#   - storing every intermediate result in memory: enables resume + debug.
# ============================================================================
class Orchestrator:
    def __init__(self, tools: list[Tool], max_steps: int = 5) -> None:
        self.tools = {t.name: t for t in tools}     # O(1) dispatch
        self.max_steps = max_steps
        self.memory = Memory()

    def run(self, user_input: str) -> str:
        plan = planner(user_input, self.memory)

        for step, action in enumerate(plan):
            # SAFETY RAIL #1: step budget. This single line is what stops
            # a confused agent from burning $1000 of OpenAI credit overnight.
            if step >= self.max_steps:
                return "ERROR: step budget exceeded"

            if action.kind == "tool":
                # In production, validate action.args against a schema HERE
                # (Skill 2) before calling .fn. Skipping validation = the
                # LLM gets to crash your code by sending {"city": null}.
                result = self.tools[action.name].fn(**action.args)
                self.memory.put(f"step_{step}", result)

            elif action.kind == "subagent":
                # Context isolation: the sub-agent sees ONLY the prior step's
                # output, not the whole memory.
                last = self.memory.get(f"step_{step - 1}") or ""
                self.memory.put(f"step_{step}", summarizer_subagent(str(last)))

            elif action.kind == "final":
                # Compose the user-facing answer from memory in plain code.
                # Cheaper, deterministic, and you can unit-test it.
                parts = list(self.memory._store.values())
                return " | ".join(map(str, parts))

        return "no final action returned"


# ============================================================================
# 6) WIRE IT UP
# ============================================================================
if __name__ == "__main__":
    tools = [
        Tool("get_weather", "Get current weather for a city.", get_weather),
        Tool("add_numbers", "Add two integers.", add_numbers),
    ]
    agent = Orchestrator(tools)
    print("Q1:", agent.run("what's the weather?"))
    print("Q2:", agent.run("add stuff"))


# ============================================================================
# PART C — PITFALLS & ANTI-PATTERNS
# ============================================================================
# ❌  No step budget.                          → infinite loop, billable.
# ❌  Tool call results not persisted.         → duplicate API calls on retry.
# ❌  LLM composes the final message after seeing all intermediate state.
#       → expensive, slow, easy to hallucinate. Compose in code when possible.
# ❌  Unbounded tool list in the prompt.       → tool-selection accuracy drops
#       after ~15 tools. Group hierarchically.
# ❌  Mixing "what to do" (planning) with "doing" (tool body) in one prompt.
#       → untestable. Untraceable. Re-runnable only by replaying the LLM call.
# ❌  Sub-agent that returns its scratchpad. → defeats the point of isolation.
# ❌  Memory == the entire chat history. → context bloat; quality drops past
#       ~20 turns even with 200k context windows ("lost in the middle").
#
# PRODUCTION CHECKLIST
# --------------------
# [ ] Step budget enforced (≤10 for most agents).
# [ ] Wall-clock timeout enforced.
# [ ] Every tool call result stored in memory keyed by step.
# [ ] Tool catalog ≤15 per planner level (else hierarchical).
# [ ] Memory is curated, not raw history.
# [ ] Final user-facing message composed in code when shape is fixed.
# [ ] Sub-agents only when context isolation buys you something measurable.
#
# FURTHER READING
# ---------------
# - "ReAct: Synergizing Reasoning and Acting in Language Models" (Yao 2022).
# - LangGraph docs (state machines for agents).
# - Anthropic's "Building Effective Agents" blog post — the canonical taxonomy.
# ============================================================================
