/* ============================================================================
 * SKILL 4 — RELIABILITY ENGINEERING (Java)
 * ============================================================================
 *
 * READ skill_4_reliability.py for the full theory. Summary:
 *   - Four failure modes: TRANSIENT, SLOW, SUSTAINED, PERMANENT.
 *   - Four patterns: TIMEOUT, RETRY (with jitter), CIRCUIT BREAKER, FALLBACK.
 *   - Idempotency keys on writes. Retry only retryable errors.
 *   - Circuit breaker OUTSIDE retry, not inside.
 *
 *
 * PART A — JVM RELIABILITY STACK
 * ============================================================================
 *
 * RESILIENCE4J — THE STANDARD
 * ---------------------------
 * - Retry: declarative retry with exp backoff + jitter.
 * - CircuitBreaker: state machine with sliding-window failure rate.
 * - TimeLimiter: enforces a wall-clock cap on async operations.
 * - Bulkhead: limits concurrent calls to a downstream (prevents one slow
 *   service from exhausting your thread pool).
 * - RateLimiter: client-side rate limiting (respect upstream's limits).
 *
 * They COMPOSE via the Decorators API:
 *   Decorators.ofSupplier(() -> httpCall())
 *       .withTimeLimiter(timeLimiter, scheduler)
 *       .withCircuitBreaker(breaker)
 *       .withRetry(retry)
 *       .withBulkhead(bulkhead)
 *       .decorate();
 *
 * Order matters. The OUTERMOST decorator is the outer try/catch.
 * Recommended order from outside to inside: Bulkhead → CircuitBreaker →
 * Retry → TimeLimiter → call.
 *
 *
 * SPRING / SPRING BOOT INTEGRATION
 * --------------------------------
 * - resilience4j-spring-boot3 starter: configure via application.yml,
 *   apply via annotations (@Retry, @CircuitBreaker, @TimeLimiter).
 * - Spring Cloud Circuit Breaker: vendor-neutral abstraction; uses
 *   Resilience4j by default.
 *
 *
 * HTTP CLIENT TIMEOUTS (NON-NEGOTIABLE)
 * -------------------------------------
 *   HttpClient client = HttpClient.newBuilder()
 *       .connectTimeout(Duration.ofSeconds(5))   // TCP handshake
 *       .build();
 *   HttpRequest req = HttpRequest.newBuilder(uri)
 *       .timeout(Duration.ofSeconds(30))         // total request
 *       .build();
 *
 * If you use Apache HttpClient 5 or OkHttp, set BOTH connect and read
 * timeouts. The library default for read timeout is often "infinite" —
 * a known cause of production thread starvation.
 *
 *
 * VIRTUAL THREADS (JDK 21+) AND RELIABILITY
 * -----------------------------------------
 * Virtual threads make blocking I/O cheap, which means you can use
 * straightforward synchronous code with TimeLimiter where you used to
 * need CompletableFuture chains. Highly recommended for new code.
 *
 *
 * PART B — PRACTICAL APPLICATIONS
 * ============================================================================
 *
 * STARTING NUMBERS FOR LLM CALLS
 * ------------------------------
 * - Connection timeout: 5s
 * - Read timeout: 30-60s for chat, 120s for long generations
 * - Retries: 2-3, exp backoff starting at 500ms, jitter ±100ms
 * - Retry on: 408, 429, 500, 502, 503, 504, IOException, network errors
 * - Don't retry on: 400, 401, 403, 422
 * - Circuit breaker: open at 50% failures over 20 calls, cool-off 30s
 *
 *
 * REAL JAVA INCIDENTS THESE PATTERNS PREVENT
 * ------------------------------------------
 * - Tomcat thread-pool exhaustion when an LLM call hangs and there's no
 *   read timeout. Single root cause of dozens of postmortems.
 * - "Retry storm" after an LLM provider 5xx blip — without jitter, every
 *   pod retried at the same millisecond and re-tripped the upstream.
 * - Double-charging via Stripe when LangChain4j retried a `charge` tool
 *   call without forwarding an idempotency key.
 *
 *
 * THIS FILE
 * ---------
 * Hand-rolled implementations of retry + circuit breaker, no deps, so you
 * can SEE the mechanics. The interfaces are intentionally close to
 * Resilience4j so swapping is one import away.
 * ============================================================================
 */
import java.util.Random;
import java.util.concurrent.*;
import java.util.function.Supplier;

public class Skill4Reliability {

    static class TransientException extends RuntimeException {
        TransientException(String m) { super(m); }
    }
    static class PermanentException extends RuntimeException {
        PermanentException(String m) { super(m); }
    }

    static int callCount = 0;
    static Random rng = new Random(7);

    static String flakyApi(String q) {
        callCount++;
        double r = rng.nextDouble();
        if (r < 0.6)  throw new TransientException("503 service unavailable");
        if (r < 0.65) throw new PermanentException("400 bad request");
        return "ok: " + q;
    }

    // ------------------------------------------------------------------------
    // RETRY with exponential backoff + jitter.
    //   - Cap attempts. Sustained outage cannot loop forever.
    //   - Exponential: 100ms, 200ms, 400ms…
    //   - Jitter: random 0-100ms added; spreads retries across clients.
    //   - Retry ONLY TransientException — retrying 400 is wasted spam.
    // ------------------------------------------------------------------------
    static <T> T retry(Supplier<T> op, int maxAttempts) throws Exception {
        long base = 100;
        for (int attempt = 1; attempt <= maxAttempts; attempt++) {
            try {
                return op.get();
            } catch (TransientException e) {
                if (attempt == maxAttempts) throw e;
                long sleep = base * (1L << (attempt - 1)) + rng.nextInt(100);
                Thread.sleep(sleep);
            }
            // PermanentException intentionally not caught -> propagates.
        }
        throw new IllegalStateException("unreachable");
    }

    // ------------------------------------------------------------------------
    // TIMEOUT via separate thread + Future.get(timeout). For HTTP, prefer
    // the client's built-in timeout — faster and doesn't tie up a worker
    // per call.
    // ------------------------------------------------------------------------
    static <T> T withTimeout(Supplier<T> op, long ms) throws Exception {
        ExecutorService ex = Executors.newSingleThreadExecutor();
        try {
            return ex.submit(op::get).get(ms, TimeUnit.MILLISECONDS);
        } finally {
            ex.shutdownNow();
        }
    }

    // ------------------------------------------------------------------------
    // CIRCUIT BREAKER state machine.
    //   CLOSED -> OPEN  : after N consecutive failures.
    //   OPEN   -> HALF  : after `coolOff` ms.
    //   HALF   -> CLOSED on success, -> OPEN on failure.
    // OPEN state FAILS FAST — the key property that lets the downstream
    // recover without your traffic on it.
    // ------------------------------------------------------------------------
    static class CircuitBreaker {
        enum State { CLOSED, OPEN, HALF }
        private State state = State.CLOSED;
        private int failures = 0;
        private long openedAt = 0;
        private final int threshold;
        private final long coolOffMs;

        CircuitBreaker(int threshold, long coolOffMs) {
            this.threshold = threshold;  this.coolOffMs = coolOffMs;
        }

        <T> T call(Supplier<T> op) {
            long now = System.currentTimeMillis();
            if (state == State.OPEN) {
                if (now - openedAt >= coolOffMs) state = State.HALF;
                else throw new RuntimeException("circuit OPEN — failing fast");
            }
            try {
                T result = op.get();
                failures = 0;  state = State.CLOSED;
                return result;
            } catch (RuntimeException e) {
                failures++;
                if (state == State.HALF || failures >= threshold) {
                    state = State.OPEN;  openedAt = now;
                }
                throw e;
            }
        }

        State state() { return state; }
    }

    public static void main(String[] args) throws Exception {
        CircuitBreaker breaker = new CircuitBreaker(2, 1000);
        for (int i = 0; i < 8; i++) {
            try {
                // Composition: BREAKER outside, RETRY inside. The breaker
                // sees ONE attempt per logical user request, not N retries.
                final int idx = i;
                String out = breaker.call(() -> {
                    try { return retry(() -> flakyApi("q" + idx), 3); }
                    catch (RuntimeException re) { throw re; }
                    catch (Exception e) { throw new RuntimeException(e); }
                });
                System.out.printf("#%d OK   -> %s (state=%s)%n", i, out, breaker.state());
            } catch (Exception e) {
                System.out.printf("#%d FAIL -> %s (state=%s)%n",
                        i, e.getMessage(), breaker.state());
            }
            Thread.sleep(300);
        }
        System.out.println("Total upstream calls: " + callCount);
    }
}
/* ============================================================================
 * PART C — PITFALLS, CHECKLIST (full list in Python file)
 * ============================================================================
 * JAVA-SPECIFIC PITFALLS
 *   ❌  Default OkHttp/Apache client read timeout = infinite.
 *         Always set it explicitly.
 *   ❌  Wrapping a SYNC call in CompletableFuture without a bounded
 *         executor — leaks threads under load. Use Resilience4j's
 *         scheduled executor or virtual threads.
 *   ❌  Annotating with @Retryable but forgetting Spring's proxy semantics
 *         (calls within the same class bypass the annotation).
 *
 * CHECKLIST
 *   [ ] HttpClient: explicit connect AND read timeouts set.
 *   [ ] Resilience4j Retry + CircuitBreaker on every external call.
 *   [ ] Bulkhead per downstream (limits concurrent calls).
 *   [ ] Idempotency-Key forwarded on all POST/PATCH/DELETE.
 *   [ ] Breaker state metrics published (Micrometer → Prometheus).
 *   [ ] Alert on "breaker OPEN > N minutes".
 *
 * FURTHER READING
 *   - Resilience4j docs (https://resilience4j.readme.io).
 *   - Project Reactor's "How to handle errors in a reactive pipeline".
 *   - "Release It!" by Michael Nygard — canonical text on these patterns.
 * ============================================================================ */
