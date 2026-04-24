"""
================================================================================
SKILL 2 — TOOL & CONTRACT DESIGN
================================================================================

ONE-LINE DEFINITION
-------------------
A tool contract is a strict, machine-verified schema for the inputs and
outputs of every function the LLM is allowed to call.


PART A — THEORY
================================================================================

WHY THIS IS THE HIGHEST-LEVERAGE SKILL
--------------------------------------
Take any production "the AI hallucinated" bug report and dig into it. ~70%
of the time the model didn't hallucinate the FACT — it hallucinated the
ARGUMENT to a tool call. {"date": "next tuesday"} instead of "2026-05-12".
{"user_id": "the customer"} instead of "u_8841". {"amount": "$5.00"} instead
of 500 (cents).

A strict schema prevents these failures BEFORE they reach your code, and
returns a clear error the LLM can use to fix itself on the next turn. This
single discipline closes more bugs than any other AI-engineering practice.


THE FOUR LAYERS OF A TOOL CONTRACT
----------------------------------
1. TYPE: str, int, float, bool, datetime, enum… narrows the value space.
2. SHAPE: required vs optional fields, nesting, list element types.
3. CONSTRAINTS: range, regex, length, enum membership.
4. CROSS-FIELD RULES: "end_date > start_date", "currency required if amount".

Each layer catches a different class of error. You want all four.


WHY PYDANTIC (PYTHON) / HIBERNATE VALIDATOR (JAVA)
--------------------------------------------------
Both let you DECLARE the contract once as a class, and:
  - Validate at runtime with one call.
  - Auto-generate JSON Schema for the LLM provider's tool-calling API.
  - Use the same type as the function signature (no drift between docs and code).

Hand-written JSON Schema works but ALWAYS drifts from the implementation.
Single source of truth = no drift.


ERROR HANDLING — THE CRITICAL DESIGN CHOICE
-------------------------------------------
When validation fails, you have two options:

  (a) RAISE an exception across the agent boundary.
      → orchestrator dies. User sees 500 error. LLM never learns.

  (b) RETURN the error AS DATA the LLM can read.
      → LLM sees "TOOL_ERROR: date must match YYYY-MM-DD",
        retries with the right format, succeeds.

Always (b). This is the single most important rule in tool design.
Exceptions are for *programmer* errors (bug in your code). Validation
failures are *operational* events the agent can recover from.


IDEMPOTENCY — THE OTHER CRITICAL PROPERTY
-----------------------------------------
Tools that mutate state (POST /payments, DELETE /users) MUST accept an
idempotency key. Why? Because Skill 4 (reliability) will retry them, and
without an idempotency key your customer gets charged twice.

The pattern:
  1. Tool input includes `idempotency_key: str` (the LLM doesn't generate
     it; the orchestrator does, e.g. uuid4 per logical user request).
  2. Tool sends it to the upstream API in the appropriate header
     (`Idempotency-Key` for Stripe, `X-Idempotency-Key` for many others).
  3. The upstream returns the cached result on duplicate calls.


PART B — PRACTICAL APPLICATIONS
================================================================================

REAL-WORLD CASE STUDIES
-----------------------
- OpenAI Functions / Anthropic Tool Use APIs both REQUIRE you to send a
  JSON Schema for each tool. The schema you write is what the model sees.
  Bad schema → the model makes good guesses about how to call the tool;
  great schema → the model follows the contract precisely.

- Stripe's API uses idempotency keys for every POST. When a payment-agent
  retries a charge, the same key prevents double-billing. This pattern is
  copy-pasteable to any tool that wraps a payment API.

- LangChain's StructuredTool / LlamaIndex's FunctionTool / OpenAI Agents SDK
  all use Pydantic under the hood. Learn Pydantic and you've learned the
  tool-definition layer of every major framework.


COMMON TOOL ARCHETYPES (and the schema gotchas)
-----------------------------------------------
1. SEARCH tool. Input: query (str), top_k (int 1..50). Gotcha: cap top_k
   to prevent the LLM from setting it to 1000 and overflowing the context.

2. CRUD tool. Input: id, fields. Gotcha: validate ID format (UUID? int?)
   so a hallucinated "the customer's id" string doesn't reach your DB.

3. COMPUTE tool (math, code execution). Gotcha: timeout it. The LLM will
   eventually send `while True: pass`.

4. WRITE-THROUGH tool (send_email, charge_card). Gotcha: idempotency key
   + risk-tier metadata for Skill 5 (security) approval gating.

5. AGGREGATION tool (over a date range). Gotcha: cap the range. LLM will
   request 10 years of analytics; you do not want that bill.


WHEN A TOOL SHOULD NOT EXIST
----------------------------
Counter-intuitively, the best tool design decision is sometimes "delete
this tool". Symptoms:
  - The LLM never picks it.
  - It overlaps with another tool and the model picks the wrong one.
  - It does multiple things (use_case_a OR use_case_b based on a flag).
Refactor: split into two narrower tools, or merge with a sibling.


CODE WALKTHROUGH BELOW
----------------------
We model a `book_flight` tool with all four contract layers + an
idempotency key, and we show the WRONG WAY first so the failure mode
is visceral.
================================================================================
"""

from __future__ import annotations
from typing import Annotated, Literal
from pydantic import BaseModel, Field, ValidationError, field_validator


# ============================================================================
# WRONG WAY — accept whatever the LLM sends
# ----------------------------------------------------------------------------
# This is what most prototypes look like. It runs. It "works" in the demo.
# In production it dies the first time the LLM produces:
#   {"date": "next tuesday-ish", "from": null}
# and your KeyError surfaces as a 500 to the user with no path to recovery.
# ============================================================================
def book_flight_unsafe(args: dict) -> str:
    return f"Booked {args['from']} -> {args['to']} on {args['date']}"


# ============================================================================
# RIGHT WAY — declare the contract; Pydantic enforces it
# ----------------------------------------------------------------------------
# Reading guide:
#   - Annotated[T, Field(...)] couples a Python type with runtime constraints.
#   - `description=` is THE HOOK FOR THE LLM. It's shown in the auto-
#     generated JSON Schema. Bad descriptions = bad tool calls.
#   - Literal[...] becomes an enum in JSON Schema, which providers handle
#     much better than free-form strings.
#   - @field_validator handles things annotations can't (cross-field rules,
#     normalization, lookups).
# ============================================================================
class BookFlightInput(BaseModel):
    """Schema for `book_flight`. Auto-exports as JSON Schema for LLMs."""

    # IATA codes are exactly 3 letters. Encode the rule once, here.
    origin: Annotated[
        str,
        Field(min_length=3, max_length=3,
              description="IATA airport code, e.g. SFO. Three uppercase letters."),
    ]
    destination: Annotated[
        str,
        Field(min_length=3, max_length=3,
              description="IATA airport code. Must differ from origin."),
    ]

    # Regex on date so the error message is explicit ("must match YYYY-MM-DD")
    # rather than a generic "invalid datetime" the LLM struggles to fix.
    date: Annotated[
        str,
        Field(pattern=r"^\d{4}-\d{2}-\d{2}$",
              description="ISO date, format YYYY-MM-DD. Future dates only."),
    ]

    # Literal renders as a JSON Schema enum -> the LLM sees the exact options.
    cabin: Literal["economy", "business", "first"] = "economy"

    # ge / le = greater-or-equal / less-or-equal. Bound both ends.
    passengers: Annotated[int, Field(ge=1, le=9,
                                     description="Number of passengers, 1-9.")]

    # Idempotency key: the orchestrator generates it (uuid4 per user request).
    # The LLM does NOT need to invent it. We mark it Optional and let the
    # tool dispatcher fill it in. Including it in the schema documents the
    # contract for code reviewers and future-you.
    idempotency_key: str | None = None

    # ---- Custom validators ------------------------------------------------
    # Normalization: airport codes are case-insensitive in the wild. We
    # uppercase at the boundary so downstream code never has to wonder.
    @field_validator("origin", "destination")
    @classmethod
    def upper(cls, v: str) -> str:
        return v.upper()

    # Cross-field rule. `info.data` holds already-validated fields
    # (validators run top-to-bottom).
    @field_validator("destination")
    @classmethod
    def not_same_as_origin(cls, v: str, info) -> str:
        if v == info.data.get("origin"):
            raise ValueError("origin and destination must differ")
        return v


# ============================================================================
# THE TOOL
# ----------------------------------------------------------------------------
# Pattern: VALIDATE → EXECUTE → RETURN (success or error-as-data).
# The try/except is essential. WITHOUT it, the agent loop dies on bad LLM
# output. WITH it, the LLM reads the error and retries on the next turn.
# ============================================================================
def book_flight(args: dict) -> str:
    try:
        payload = BookFlightInput.model_validate(args)
    except ValidationError as e:
        # `e.errors(include_url=False)` returns a list of {loc, msg, type} —
        # perfect for the LLM to read. Stripping the docs URL keeps the
        # message short and avoids leaking internal links into model context.
        return f"TOOL_ERROR: {e.errors(include_url=False)}"

    # In real code: requests.post(airline_api, json=payload.model_dump(),
    #                              headers={"Idempotency-Key": payload.idempotency_key})
    return (
        f"Booked {payload.origin}->{payload.destination} on {payload.date} "
        f"({payload.cabin}, {payload.passengers} pax)"
    )


# ============================================================================
# AUTO-EXPORT JSON SCHEMA for the LLM provider
# ----------------------------------------------------------------------------
# OpenAI / Anthropic / Gemini / Mistral all accept tool definitions as
# JSON Schema. Generate it from the SAME class so docs and code never drift.
# ============================================================================
def tool_schema() -> dict:
    return {
        "name": "book_flight",
        "description": "Book a flight between two airports.",
        "parameters": BookFlightInput.model_json_schema(),
    }


# ============================================================================
# DEMO
# ============================================================================
if __name__ == "__main__":
    import json

    print("--- schema the LLM would see ---")
    print(json.dumps(tool_schema(), indent=2))

    print("\n--- good call ---")
    print(book_flight({
        "origin": "sfo", "destination": "jfk",
        "date": "2026-05-10", "cabin": "economy", "passengers": 2,
    }))

    print("\n--- bad call (LLM hallucinated a date) ---")
    print(book_flight({
        "origin": "SFO", "destination": "JFK",
        "date": "next tuesday", "passengers": 1,
    }))

    print("\n--- bad call (same airport) ---")
    print(book_flight({
        "origin": "SFO", "destination": "SFO",
        "date": "2026-05-10", "passengers": 1,
    }))


# ============================================================================
# PART C — PITFALLS & ANTI-PATTERNS
# ============================================================================
# ❌  Accepting `dict` or `Any` as input. → no validation, no schema, no help.
# ❌  Free-form `str` for a fixed set. → use Literal/enum so the LLM picks
#       from a closed list.
# ❌  Raising on validation failure. → kills the agent loop; LLM can't recover.
# ❌  Optional fields without defaults. → Pydantic complains; LLM sees a
#       confusing error.
# ❌  Vague descriptions ("the date"). → LLM hallucinates the format.
#       Compare: "ISO date YYYY-MM-DD, future only".
# ❌  No idempotency key on a write tool. → retries cause duplicate writes.
# ❌  Schema written by hand, code written separately. → guaranteed drift.
# ❌  One mega-tool with a `mode` flag. → split into two tools per real use case.
#
# PRODUCTION CHECKLIST
# --------------------
# [ ] Every tool has a Pydantic input model.
# [ ] Every constraint that exists in business logic is encoded as a
#     Field(...) constraint or @field_validator.
# [ ] Validation errors are returned as data, never raised across the loop.
# [ ] Write tools accept and forward an idempotency key.
# [ ] Tool descriptions are PRECISE (the LLM reads them as documentation).
# [ ] JSON Schema is auto-generated, not hand-maintained.
# [ ] Tool list is reviewed for overlap; merge or split as needed.
# [ ] Each tool has at least one unit test for both success and validation
#     failure paths.
#
# FURTHER READING
# ---------------
# - Pydantic v2 docs (https://docs.pydantic.dev/latest/) — focus on Field
#   constraints, validators, and `model_json_schema`.
# - OpenAI Function Calling guide — the schema format you're targeting.
# - Stripe's "Idempotent Requests" doc — the canonical idempotency pattern.
# ============================================================================
