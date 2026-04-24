"""
================================================================================
SKILL 6 — EVALUATION & OBSERVABILITY
================================================================================

ONE-LINE DEFINITION
-------------------
Observability lets you see what happened in any one session; evaluation
lets you measure whether a change makes the system better or worse on
average. You need both.


PART A — THEORY
================================================================================

WHY THESE ARE A PAIR
--------------------
Observability is REACTIVE: a user complains, you open the trace, you see
that retrieval returned irrelevant chunks. You fix it. One user.

Evaluation is PROACTIVE: before shipping a prompt change, you run it
against 200 frozen test cases and confirm the score didn't drop. This
catches the cases where your "fix" helps the original bug but breaks
something else.

Teams with only observability spend forever chasing one-off bugs. Teams
with only evaluation ship "average improvements" that fail catastrophically
on the long tail. Teams with both ship confidently.


THE THREE PILLARS OF OBSERVABILITY
----------------------------------
Borrowed from general distributed systems — they map cleanly onto agents:

  1. LOGS — discrete events with structured fields.
            ("tool_call", tool="get_weather", args={"city": "Paris"})
  2. METRICS — numerical aggregates over time.
            (p95 latency, tokens/request, $/request, retry rate)
  3. TRACES — the request's journey across components.
            (root span "agent.run" with child spans for each tool call,
             LLM call, retrieval step)

Traces are where most of the debugging value lives for agents because
they show CAUSAL structure: "the answer was wrong because retrieve()
returned chunk-37 which had irrelevant content because chunking was
done with size=1000 and the relevant doc got split".


SPANS — THE ATOMIC UNIT
-----------------------
A SPAN is a named, timed operation. Spans nest: a parent span contains
children. Each span carries ATTRIBUTES (key-value pairs) that describe
what happened. The set of nested spans for one request is a TRACE.

What attributes to set on EVERY LLM span (semi-standardized as the OTel
GenAI semantic conventions):
  - llm.model               (which model)
  - llm.temperature, llm.max_tokens
  - llm.prompt.tokens       (prompt token count for cost calc)
  - llm.completion.tokens   (response token count)
  - llm.cost.usd            (precomputed)
  - llm.tool_calls          (list of tool names if any)

What to set on a TOOL span:
  - tool.name, tool.args (redacted), tool.duration_ms, tool.error_type

What to set on a RETRIEVAL span:
  - retrieval.query, retrieval.k, retrieval.top_doc_ids,
    retrieval.top_score


EVALUATION — THE THREE GRADER TYPES
-----------------------------------
Cheapest first:

  1. EXACT/CONTAINS/REGEX — "answer must contain 'refund within 14 days'".
     Use when there's a known correct token. Free, deterministic, fast.
     Drawbacks: brittle to phrasing changes.

  2. PROGRAMMATIC — for structured outputs. "Output is valid JSON matching
     schema X" / "code compiles and passes test Y" / "SQL returns the
     expected row count". Free, deterministic, harder to write.

  3. LLM-AS-JUDGE — a separate LLM grades the output against a rubric.
     "Score 1-5 for {accuracy, completeness, faithfulness}". Required for
     open-ended outputs. CALIBRATE: have humans grade ~50 cases, compare
     to LLM judgments, adjust the rubric until they agree.

Use the cheapest grader that works. Most production eval suites are 80%
exact/contains, 15% programmatic, 5% LLM judge.


EVAL DATA — WHERE TO GET IT
---------------------------
- Seed: 20-50 cases you author by hand for the most common journeys.
- Production: every flagged session (thumbs-down, escalation) becomes a
  candidate. Curate weekly.
- Regression: every fixed bug becomes a permanent test case.
- Adversarial: red-team attacks (Skill 5) that you actually want to
  block.

Eval set quality matters MORE than the model you're testing. A 30-case
suite that covers your real tail is better than a 3000-case academic
benchmark.


COST AND LATENCY ARE FIRST-CLASS METRICS
----------------------------------------
Track per-request:
  - Input tokens, output tokens, cost (in $).
  - End-to-end latency, broken down by component.
  - Tool retry count.
Plot p50/p95/p99. The p99 is what enterprise customers feel; the p50 is
what looks good in your dashboards.


PART B — PRACTICAL APPLICATIONS
================================================================================

THE VENDOR LANDSCAPE
--------------------
Tracing/Observability:
  - OpenTelemetry — open standard. Works everywhere. The right default.
  - Langfuse, LangSmith, Helicone, Phoenix — LLM-specialized observability
    backends. Plug into OTel.
  - Honeycomb, Datadog, Grafana — general-purpose; good if you're already
    on them.

Eval frameworks:
  - OpenAI Evals — original framework, JSON-config style.
  - Promptfoo — CLI-first, comparison across providers/models.
  - Braintrust, LangSmith Evals — managed; good UX for LLM judge.
  - DeepEval, Ragas — Python libraries, good for CI.


CI INTEGRATION — THE WORKFLOW
-----------------------------
1. Engineer changes a prompt or tool.
2. CI runs the eval suite (cached when prompt unchanged).
3. CI computes ΔScore vs main branch.
4. If ΔScore < threshold (e.g. -2%), block merge.
5. Eval report is posted as a PR comment with case-level diffs.

This single workflow is how mature LLM teams ship without fear. The eval
suite is the test suite of an LLM application.


THE POST-MORTEM PATTERN
-----------------------
When something goes wrong:
  1. Find the trace (user reports a session ID, or you grep logs).
  2. Open the trace tree. Identify which span actually failed.
  3. ~80% of the time it's NOT the prompt. It's a tool error, a retrieval
     miss, or a stale cached embedding. Don't tweak the prompt first.
  4. Add the bad case to the eval suite as a regression test.
  5. Fix the underlying issue. Re-run evals to confirm.


CODE WALKTHROUGH BELOW
----------------------
We use OpenTelemetry's Python SDK with the ConsoleSpanExporter so the
traces print to stdout. To send to Honeycomb / Datadog / Langfuse: swap
ConsoleSpanExporter for OTLPSpanExporter and add the endpoint env var.
================================================================================
"""

from __future__ import annotations
import time
from dataclasses import dataclass

from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor, ConsoleSpanExporter,
)


# ============================================================================
# TRACING SETUP — done ONCE at app startup
# ----------------------------------------------------------------------------
# TracerProvider: factory for tracers.
# BatchSpanProcessor: batches spans before sending. Efficient under load.
# ConsoleSpanExporter: prints to stdout. In prod use OTLPSpanExporter.
# ============================================================================
provider = TracerProvider()
provider.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter()))
trace.set_tracer_provider(provider)
tracer = trace.get_tracer("agent")


# ============================================================================
# A) OBSERVABILITY — instrument every external call
# ----------------------------------------------------------------------------
# `start_as_current_span` automatically nests under whatever span is
# currently active. That's how the trace tree forms.
# ============================================================================
def fake_llm(prompt: str) -> str:
    time.sleep(0.05)
    return f"answer({len(prompt)} chars)"


def retrieve(query: str) -> list[str]:
    with tracer.start_as_current_span("retrieve") as span:
        span.set_attribute("retrieval.query", query)
        time.sleep(0.02)
        docs = [f"doc-{i}" for i in range(3)]
        span.set_attribute("retrieval.k", len(docs))
        span.set_attribute("retrieval.top_doc_ids", str(docs))
        return docs


def call_llm(prompt: str, model: str = "gpt-x") -> str:
    with tracer.start_as_current_span("llm.call") as span:
        # OTel GenAI semantic conventions — `llm.*` keys are standard so
        # dashboards built across teams can aggregate consistently.
        span.set_attribute("llm.model", model)
        span.set_attribute("llm.prompt.tokens", len(prompt) // 4)  # rough
        out = fake_llm(prompt)
        span.set_attribute("llm.completion.tokens", len(out) // 4)
        # Cost estimate. Real impl: lookup table of price-per-1k-tokens.
        cost = (len(prompt) + len(out)) / 4 * 0.000002
        span.set_attribute("llm.cost.usd", round(cost, 6))
        return out


def agent_run(question: str) -> str:
    # ROOT span ties the whole request together. Every child below
    # appears as a node in the same trace tree in your observability tool.
    with tracer.start_as_current_span("agent.run") as span:
        span.set_attribute("user.question", question)
        docs = retrieve(question)
        prompt = f"Q: {question}\nDocs: {docs}"
        answer = call_llm(prompt)
        span.set_attribute("answer.length", len(answer))
        return answer


# ============================================================================
# B) EVALUATION
# ----------------------------------------------------------------------------
# An eval set is two things:
#   1. A FROZEN list of inputs.
#   2. A GRADER function per input.
# Run in CI on every PR. A score regression below a threshold blocks merge.
# ============================================================================
@dataclass
class EvalCase:
    question: str
    must_contain: str          # cheapest grader: substring match


EVAL_SET = [
    EvalCase("What is our refund policy?", "answer"),
    EvalCase("How long is shipping?",      "answer"),
]


def run_eval(cases: list[EvalCase]) -> dict:
    passed = 0
    case_results = []
    for c in cases:
        out = agent_run(c.question)
        ok = c.must_contain in out
        case_results.append({"q": c.question, "passed": ok, "output": out})
        if ok:
            passed += 1
    return {
        "total":  len(cases),
        "passed": passed,
        "score":  passed / len(cases),
        "cases":  case_results,
    }


# ============================================================================
# DEMO
# ============================================================================
if __name__ == "__main__":
    print("--- single run (spans printed below) ---")
    print(agent_run("What is our refund policy?"))

    print("\n--- eval ---")
    report = run_eval(EVAL_SET)
    print(f"score: {report['score']:.0%} ({report['passed']}/{report['total']})")


# ============================================================================
# PART C — PITFALLS & ANTI-PATTERNS
# ============================================================================
# ❌  Logging the raw prompt without redaction. → PII / secrets in your log
#       backend, retained for years.
# ❌  Spans without attributes. → "function ran for 320ms" tells you nothing.
# ❌  No trace ID surfaced to the user. → support cannot find their session.
# ❌  Eval cases hand-written once, never updated. → drifts from production.
# ❌  Only LLM-as-judge graders. → expensive AND high variance. Mix grader
#       types.
# ❌  Eval suite that always scores 100%. → too easy; add adversarial cases.
# ❌  Tweaking the prompt without re-running evals. → hidden regressions.
# ❌  Treating user thumbs as your eval signal. → biased and noisy. Use them
#       as a CANDIDATE source for new eval cases, not as the eval itself.
# ❌  No cost / latency metrics. → first you'll know about a 10x regression
#       is the bill or an irate customer.
#
# PRODUCTION CHECKLIST
# --------------------
# [ ] Every external call wrapped in a span with rich attributes.
# [ ] Trace ID surfaced to the user on errors.
# [ ] Cost per request logged (prompt + completion tokens × price).
# [ ] p50, p95, p99 latency tracked per endpoint.
# [ ] ≥20 frozen eval cases per critical user journey.
# [ ] Eval runs in CI on every PR; regression blocks merge.
# [ ] Eval suite grows weekly from production thumbs-down + bug reports.
# [ ] LLM-judge graders calibrated against human grades quarterly.
# [ ] Logs redact PII / secrets BEFORE write.
#
# FURTHER READING
# ---------------
# - OpenTelemetry GenAI Semantic Conventions (the standard attribute names).
# - "AI Engineering" by Chip Huyen — chapter on evaluation is excellent.
# - Hamel Husain's blog on LLM evals — best practical guide currently online.
# - Charity Majors on observability (general but the mindset transfers).
# ============================================================================
