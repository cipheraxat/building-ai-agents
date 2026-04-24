"""
================================================================================
SKILL 4 — RELIABILITY ENGINEERING
================================================================================

ONE-LINE DEFINITION
-------------------
Reliability engineering is the discipline of making your agent survive the
inevitable failures of the LLMs, APIs, and networks it depends on.


PART A — THEORY
================================================================================

THE FOUR FAILURE MODES YOU WILL FACE
------------------------------------
1. TRANSIENT — temporary blip (network packet drop, brief 503). Retrying
   in 200ms succeeds.
2. SLOW — request hangs or response trickles. Holds your worker thread
   hostage; under load you run out of threads and die.
3. SUSTAINED — downstream is genuinely down. Retrying just amplifies the
   outage (for them) and burns your budget (for you).
4. PERMANENT — your request is wrong (400 bad request, 401 auth). No
   amount of retrying helps.

Each failure mode has a corresponding pattern. You need all of them, in the
right order:

   TIMEOUT    →  bound how long ANY single call can take.
   RETRY      →  survive transient failures with backoff + jitter.
   CIRCUIT    →  stop hammering a downstream that's clearly down.
   FALLBACK   →  degrade gracefully when the primary is unavailable.


WHY EXPONENTIAL BACKOFF + JITTER
--------------------------------
Linear retry (sleep 100ms each time) means 100 clients all retry at the
same millisecond after the same outage. The downstream comes back up,
gets hit with the entire pent-up storm, falls over again. This is called
the THUNDERING HERD problem.

Exponential backoff: 100ms, 200ms, 400ms, 800ms… spreads retries over time.
Jitter (add random 0-100ms to each delay) spreads them across CLIENTS.
Together: the downstream sees a smooth recovery curve instead of a wall.


THE CIRCUIT BREAKER STATE MACHINE
---------------------------------
A small piece of state in front of every flaky downstream:

    ┌────────┐  N consecutive failures  ┌────────┐
    │ CLOSED │ ─────────────────────────▶│  OPEN  │
    └────────┘                           └───┬────┘
        ▲                                    │ cool-off elapsed
        │ probe succeeds                     ▼
        │                              ┌────────────┐
        └──────────────────────────────│ HALF-OPEN  │
                  probe fails ─────────▶  back to OPEN
                                       └────────────┘

  - CLOSED: normal. Count failures.
  - OPEN: reject calls instantly ("fail fast"). Saves your latency
    AND lets the downstream recover without your traffic on it.
  - HALF-OPEN: let exactly ONE call through to test recovery.

Without a breaker, a sustained outage produces this disaster:
  user request → retry 1 (timeout, 30s) → retry 2 (timeout, 30s) → fail
  Total: 60s of wasted user time per request, multiplied by every concurrent
  user. With a breaker tripped: 1ms fail-fast per request.


WHAT IS NOT RETRYABLE
---------------------
- 400, 401, 403, 404, 409, 422 — your request is wrong; retrying is spam.
  EXCEPTIONS: 408 (request timeout) and 429 (too many requests, with
  Retry-After header) are retryable.
- Non-idempotent writes WITHOUT an idempotency key. Retrying a POST that
  charges a card = double charge. Solution: idempotency keys (Skill 2).


WHERE TIMEOUTS LIVE
-------------------
Timeouts have THREE layers, all needed:
  1. CONNECTION timeout — how long to wait to ESTABLISH the TCP connection
     (default in many libs is "forever"; set this to a few seconds).
  2. READ timeout — how long to wait for bytes once the connection is open.
  3. TOTAL/REQUEST timeout — outer cap regardless of what happens inside.

For LLM calls specifically: the response trickles in via SSE. Use a
"first-byte" timeout (was anything received in N seconds?) PLUS a total
timeout. Otherwise a stuck stream holds a worker forever.


GRACEFUL DEGRADATION
--------------------
The mature reliability story isn't "always succeed". It's "fail in a way
the user can use":
  - Primary LLM down → fall back to a cheaper/different model.
  - Vector DB slow → fall back to keyword search.
  - Search API timeout → return cached results with a "stale" badge.
  - Tool unavailable → tell the user what you would have done instead.


PART B — PRACTICAL APPLICATIONS
================================================================================

REAL-WORLD INCIDENTS THESE PATTERNS PREVENT
-------------------------------------------
- "Gemini outage of 2024-Q3": teams without circuit breakers saw cascading
  timeouts across every feature using LLMs; teams WITH breakers degraded
  feature-by-feature and stayed mostly up.
- The "OpenAI cost incident" pattern: agent retries indefinitely on a 500,
  burns $5k of credits in an hour. A retry cap turns this from a P0 into
  a P3.
- Stripe-style payment double-charges from retried POSTs without
  idempotency keys: a multi-million-dollar class of bug, eliminated by
  one HTTP header.


WHAT TO SET FOR LLM CALLS (RULES OF THUMB)
------------------------------------------
- Connection timeout: 5s.
- First-byte timeout: 30s.
- Total timeout: 60s for chat, 120s for long generations.
- Retries: 2-3 max, exponential backoff starting at 500ms, with jitter.
- Retry on: 429, 500, 502, 503, 504, network errors.
- Do NOT retry on: 400, 401, 403, 422.
- Circuit breaker: trip after 5 failures in 10 seconds, cool off 30s.

Tune these to your latency budget. The point is: have explicit numbers,
not "whatever the library defaults to".


PRODUCTION LIBRARIES
--------------------
Python: `tenacity` (retries), `httpx` (timeouts built in), `pybreaker`
(circuit breaker), `aiocircuitbreaker` (async).
Java:   Resilience4j (Retry, CircuitBreaker, TimeLimiter, Bulkhead — all
        compose). Spring Cloud Circuit Breaker if you're in Spring.

Cloud: AWS Lambda has retries built into its event sources (with config).
GCP Cloud Tasks has built-in retry+backoff. If you're already on these,
use them — one less thing to maintain.


CODE WALKTHROUGH BELOW
----------------------
We use `tenacity` for retry (production-grade) and a hand-rolled circuit
breaker (educational — you can SEE the state machine). In production swap
for `pybreaker`.
================================================================================
"""

from __future__ import annotations
import random
import time
from dataclasses import dataclass
from tenacity import (
    retry, stop_after_attempt, wait_exponential_jitter,
    retry_if_exception_type, RetryError,
)


# ============================================================================
# A FAKE FLAKY SERVICE
# ----------------------------------------------------------------------------
# Real downstreams fail in many ways; we model the two that matter for
# retry decisions: transient (retryable) vs permanent (not).
# ============================================================================
class TransientError(Exception): ...
class PermanentError(Exception): ...


_call_count = 0


def flaky_api(query: str) -> str:
    global _call_count
    _call_count += 1
    r = random.random()
    if r < 0.6:
        raise TransientError("503 service unavailable")
    if r < 0.65:
        raise PermanentError("400 bad request")
    return f"ok: {query}"


# ============================================================================
# 1+2) TIMEOUT + RETRY
# ----------------------------------------------------------------------------
# tenacity decorator composes the policy:
#   stop_after_attempt(3)              → cap iterations
#   wait_exponential_jitter(0.1, 2.0)  → 0.1s, 0.2s, 0.4s + jitter, capped 2s
#   retry_if_exception_type(Transient) → don't retry permanent errors
#   reraise=True                       → propagate the original exception
#
# (TIMEOUT itself: in real code, set on the HTTP client:
#  httpx.get(url, timeout=httpx.Timeout(connect=5.0, read=30.0)). Our fake
#  call returns instantly so we don't show that line — but in production it
#  goes RIGHT here.)
# ============================================================================
@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential_jitter(initial=0.1, max=2.0),
    retry=retry_if_exception_type(TransientError),
    reraise=True,
)
def call_with_retry(query: str) -> str:
    # Production: requests.get(url, timeout=(5, 30))   # (connect, read)
    return flaky_api(query)


# ============================================================================
# 3) CIRCUIT BREAKER state machine
# ----------------------------------------------------------------------------
# The breaker wraps any callable. On `threshold` consecutive failures it
# trips (CLOSED → OPEN). After `cool_off` seconds it allows ONE probe
# (OPEN → HALF). Probe success returns to normal; probe failure goes back
# to OPEN.
# ============================================================================
@dataclass
class CircuitBreaker:
    threshold: int = 3
    cool_off: float = 5.0
    failures: int = 0
    state: str = "CLOSED"
    opened_at: float = 0.0

    def call(self, fn, *args, **kwargs):
        now = time.monotonic()  # monotonic clock can't go backwards (NTP-safe)

        if self.state == "OPEN":
            if now - self.opened_at >= self.cool_off:
                self.state = "HALF"
            else:
                # FAIL FAST. Saves user-facing latency AND lets the
                # downstream recover without our traffic.
                raise RuntimeError("circuit OPEN — failing fast")

        try:
            result = fn(*args, **kwargs)
        except Exception:
            self.failures += 1
            if self.state == "HALF" or self.failures >= self.threshold:
                self.state = "OPEN"
                self.opened_at = now
            raise

        # Success path resets state.
        self.failures = 0
        self.state = "CLOSED"
        return result


# ============================================================================
# DEMO
# ============================================================================
if __name__ == "__main__":
    random.seed(7)
    breaker = CircuitBreaker(threshold=2, cool_off=1.0)

    for i in range(8):
        try:
            # Composition order matters: BREAKER on the outside, RETRY inside.
            # If we swapped them, each retry would tick down the breaker
            # separately and trip it after one logical user request.
            out = breaker.call(call_with_retry, f"q{i}")
            print(f"#{i} OK   -> {out}  (state={breaker.state})")
        except RetryError:
            print(f"#{i} FAIL -> exhausted retries (state={breaker.state})")
        except Exception as e:
            print(f"#{i} FAIL -> {type(e).__name__}: {e} (state={breaker.state})")
        time.sleep(0.3)

    print(f"\nTotal upstream calls made: {_call_count}")


# ============================================================================
# PART C — PITFALLS & ANTI-PATTERNS
# ============================================================================
# ❌  No timeouts. → one slow call freezes a worker; under load you OOM.
# ❌  Infinite retries. → outage burns budget; thundering herd on recovery.
# ❌  Retrying 4xx errors. → spam; your request is wrong, not the network.
# ❌  Retrying non-idempotent writes without an idempotency key. → duplicate
#       state changes.
# ❌  No circuit breaker. → during sustained outage, every user waits the
#       full retry cycle; latency tanks, queues back up, cascade failure.
# ❌  Retry INSIDE breaker (wrong order). → one user request consumes
#       multiple breaker "votes".
# ❌  Same retry policy for all downstreams. → critical paths and best-
#       effort calls need different budgets.
# ❌  Logging every retry as an ERROR. → alert fatigue. WARN for retries,
#       ERROR only when the operation finally fails.
#
# PRODUCTION CHECKLIST
# --------------------
# [ ] Every external call has connection + read + total timeouts set.
# [ ] Retries have a max attempts cap.
# [ ] Backoff is exponential WITH jitter.
# [ ] Retry only on retryable error classes (5xx, 408, 429, network).
# [ ] Write tools forward an idempotency key.
# [ ] Circuit breaker per downstream dependency.
# [ ] Fallback path defined for every critical dependency.
# [ ] Retry attempts are logged at WARN, not ERROR.
# [ ] Breaker state changes emit metrics (Prometheus / Datadog) so you can
#     alert on "X minutes in OPEN state".
#
# FURTHER READING
# ---------------
# - AWS Architecture Blog: "Exponential Backoff and Jitter" (the original).
# - Resilience4j docs (transferable patterns even if you don't use Java).
# - "Release It!" by Michael Nygard — chapters on Circuit Breaker, Bulkhead,
#   Timeouts. The canonical text on this topic.
# ============================================================================
