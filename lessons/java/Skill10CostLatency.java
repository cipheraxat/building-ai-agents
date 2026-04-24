/* ============================================================================
 * SKILL 10 — COST & LATENCY ENGINEERING (Java)
 * ============================================================================
 *
 * READ skill_10_cost_latency.py for the full theory.
 *
 *
 * PART A — THEORY (CONDENSED)
 * ============================================================================
 * Four levers, in order of impact:
 *   1. CACHE   — exact + semantic + provider-native (OpenAI/Anthropic).
 *   2. ROUTE   — cheap model first; escalate on low confidence.
 *   3. STREAM  — TTFT < total; perceived latency wins.
 *   4. BUDGET  — hard $/tokens cap per request; fail closed.
 *
 * Plus PARALLELIZE independent tool calls (virtual threads make this trivial).
 *
 *
 * PART B — JVM-SPECIFIC PRACTICAL APPLICATIONS
 * ============================================================================
 *
 * STACK CHOICES (Apr 2026)
 * ------------------------
 * - Caches:        Caffeine (in-process), Redis (cluster-wide), Hazelcast.
 * - Gateways:      LiteLLM (HTTP, language-agnostic), Portkey, Helicone.
 * - Routing:       OpenRouter / Martian / NotDiamond — call from Java via HTTP.
 * - Observability: Micrometer + OpenTelemetry — spend & latency as metrics.
 * - Streaming:     Spring WebFlux SSE; LangChain4j StreamingChatLanguageModel.
 *
 * WHY JAVA WINS HERE
 * ------------------
 * - Virtual threads (JDK 21+) — fan-out tool calls without thread-pool sizing.
 * - Caffeine: best-in-class in-process cache (W-TinyLFU); near-zero overhead.
 * - Micrometer: cost/latency as first-class metrics shipped to Prometheus,
 *   Datadog, CloudWatch with one-line config.
 * - Spring WebFlux SSE: streaming responses without callback hell.
 *
 * WHAT TO BUILD FIRST
 * -------------------
 * 1. Per-request $ and tokens recorded as Micrometer counters/timers.
 * 2. Hard max_$ + max_tokens enforced in the request path.
 * 3. Provider prompt cache enabled (OpenAI/Anthropic config).
 * 4. Streaming end-to-end.
 * 5. THEN consider semantic cache + model router.
 *
 *
 * CODE WALKTHROUGH BELOW
 * ============================================================================
 * Stdlib-only mirror of the Python file:
 *   1) ExactCache       — SHA-256 → response.
 *   2) SemanticCache     — toy bag-of-words + cosine; threshold gated.
 *   3) ModelRouter       — cheap-first, escalate on low confidence.
 *   4) BudgetGuard       — hard cap; throws BudgetExceededException.
 *   5) LatencyTracker     — sliding-window p50/p95/p99.
 *   6) Orchestrator       — wires them together for one request.
 * ============================================================================
 */

import java.security.MessageDigest;
import java.util.*;
import java.util.concurrent.ConcurrentHashMap;
import java.util.regex.Pattern;

public class Skill10CostLatency {

    // ======================================================================
    // 1) EXACT CACHE — prompt SHA-256 → response. TTL eviction.
    // ======================================================================

    public record CacheEntry(String response, double costUsd, long tsMs) {}

    public static class ExactCache {
        private final long ttlMs;
        private final Map<String, CacheEntry> store = new ConcurrentHashMap<>();
        public int hits = 0, misses = 0;
        public ExactCache(long ttlMs) { this.ttlMs = ttlMs; }

        private static String key(String prompt) {
            try {
                MessageDigest md = MessageDigest.getInstance("SHA-256");
                byte[] d = md.digest(prompt.getBytes());
                StringBuilder sb = new StringBuilder();
                for (byte b : d) sb.append(String.format("%02x", b));
                return sb.toString();
            } catch (Exception e) { throw new RuntimeException(e); }
        }

        public CacheEntry get(String prompt) {
            CacheEntry e = store.get(key(prompt));
            if (e != null && System.currentTimeMillis() - e.tsMs() <= ttlMs) {
                hits++; return e;
            }
            misses++; return null;
        }
        public void put(String prompt, String response, double cost) {
            store.put(key(prompt), new CacheEntry(response, cost, System.currentTimeMillis()));
        }
    }

    // ======================================================================
    // 2) SEMANTIC CACHE — bag-of-words cosine; threshold gated.
    //    PRODUCTION: real embedder + vector DB; gate with eval set.
    // ======================================================================

    private static final Pattern TOK = Pattern.compile("\\s+");

    static Map<String, Integer> embed(String text) {
        Map<String, Integer> v = new HashMap<>();
        for (String w : TOK.split(text.toLowerCase().trim())) {
            if (!w.isEmpty()) v.merge(w, 1, Integer::sum);
        }
        return v;
    }

    static double cosine(Map<String, Integer> a, Map<String, Integer> b) {
        if (a.isEmpty() || b.isEmpty()) return 0.0;
        double dot = 0;
        for (var e : a.entrySet()) dot += e.getValue() * b.getOrDefault(e.getKey(), 0);
        double na = 0, nb = 0;
        for (int v : a.values()) na += v * v;
        for (int v : b.values()) nb += v * v;
        return (na > 0 && nb > 0) ? dot / (Math.sqrt(na) * Math.sqrt(nb)) : 0.0;
    }

    public static class SemanticCache {
        private final double threshold;
        private final List<Map.Entry<Map<String, Integer>, String>> entries = new ArrayList<>();
        public int hits = 0, misses = 0;
        public SemanticCache(double threshold) { this.threshold = threshold; }

        public String get(String prompt) {
            Map<String, Integer> v = embed(prompt);
            String best = null; double bestScore = 0;
            for (var e : entries) {
                double s = cosine(v, e.getKey());
                if (s > bestScore) { bestScore = s; best = e.getValue(); }
            }
            if (best != null && bestScore >= threshold) { hits++; return best; }
            misses++; return null;
        }

        public void put(String prompt, String response) {
            entries.add(Map.entry(embed(prompt), response));
        }
    }

    // ======================================================================
    // 3) MODEL ROUTER (cascade) — cheap first, escalate on low confidence.
    // ======================================================================

    public record ModelResponse(String text, double confidence, double costUsd, String model) {}

    static ModelResponse cheapModel(String prompt) {
        String low = prompt.toLowerCase();
        boolean tricky = low.contains("code") || low.contains("proof")
                || low.contains("contract") || low.contains("diagnose");
        return new ModelResponse(
                "[cheap] echo: " + prompt.substring(0, Math.min(60, prompt.length())),
                tricky ? 0.4 : 0.9,
                0.0001 * Math.max(1, prompt.length() / 100),
                "cheap-7b"
        );
    }

    static ModelResponse expensiveModel(String prompt) {
        return new ModelResponse(
                "[expensive] careful answer to: " + prompt.substring(0, Math.min(60, prompt.length())),
                0.97,
                0.002 * Math.max(1, prompt.length() / 100),
                "frontier-200b"
        );
    }

    public static class ModelRouter {
        private final double threshold;
        public ModelRouter(double threshold) { this.threshold = threshold; }
        public ModelResponse call(String prompt) {
            ModelResponse first = cheapModel(prompt);
            if (first.confidence() >= threshold) return first;
            ModelResponse second = expensiveModel(prompt);
            // We DID pay for the cheap try — keep both costs in the record.
            return new ModelResponse(second.text(), second.confidence(),
                    second.costUsd() + first.costUsd(), second.model());
        }
    }

    // ======================================================================
    // 4) BUDGET GUARD — hard caps; FAIL CLOSED.
    // ======================================================================

    public static class BudgetExceededException extends RuntimeException {
        public BudgetExceededException(String m) { super(m); }
    }

    public static class BudgetGuard {
        public final double maxUsd;
        public final int maxTokens;
        public double spentUsd = 0;
        public int spentTokens = 0;
        public BudgetGuard(double maxUsd, int maxTokens) {
            this.maxUsd = maxUsd; this.maxTokens = maxTokens;
        }
        public void charge(double usd, int tokens) {
            spentUsd += usd; spentTokens += tokens;
            if (spentUsd > maxUsd)
                throw new BudgetExceededException("$" + spentUsd + " > $" + maxUsd);
            if (spentTokens > maxTokens)
                throw new BudgetExceededException(spentTokens + " tok > " + maxTokens);
        }
    }

    // ======================================================================
    // 5) LATENCY TRACKER — sliding-window p50/p95/p99.
    // ======================================================================

    public static class LatencyTracker {
        private final ArrayDeque<Double> samples;
        private final int window;
        public LatencyTracker(int window) {
            this.window = window;
            this.samples = new ArrayDeque<>(window);
        }
        public void record(double ms) {
            if (samples.size() >= window) samples.pollFirst();
            samples.addLast(ms);
        }
        public double percentile(double p) {
            if (samples.isEmpty()) return 0;
            List<Double> s = new ArrayList<>(samples);
            Collections.sort(s);
            int k = Math.max(0, Math.min(s.size() - 1,
                    (int) Math.round(p / 100.0 * (s.size() - 1))));
            return s.get(k);
        }
        public Map<String, Object> report() {
            if (samples.isEmpty()) return Map.of("n", 0);
            double sum = 0; for (double v : samples) sum += v;
            return Map.of("n", samples.size(),
                    "p50", round1(percentile(50)),
                    "p95", round1(percentile(95)),
                    "p99", round1(percentile(99)),
                    "mean", round1(sum / samples.size()));
        }
        private static double round1(double v) { return Math.round(v * 10.0) / 10.0; }
    }

    // ======================================================================
    // 6) ORCHESTRATOR — wire cache → router → budget → tracker.
    // ======================================================================

    public static class Orchestrator {
        public final ExactCache exact       = new ExactCache(3_600_000L);
        public final SemanticCache semantic = new SemanticCache(0.92);
        public final ModelRouter router      = new ModelRouter(0.6);
        public final LatencyTracker latency  = new LatencyTracker(1000);

        public String answer(String prompt, BudgetGuard budget) {
            long t0 = System.nanoTime();
            try {
                CacheEntry hit = exact.get(prompt);
                if (hit != null) return hit.response() + "  (exact-cache, $0)";
                String sem = semantic.get(prompt);
                if (sem != null)  return sem + "  (semantic-cache, $0)";

                ModelResponse r = router.call(prompt);
                budget.charge(r.costUsd(), prompt.split("\\s+").length * 2);
                exact.put(prompt, r.text(), r.costUsd());
                semantic.put(prompt, r.text());
                return String.format("%s  (%s, $%.4f)", r.text(), r.model(), r.costUsd());
            } finally {
                latency.record((System.nanoTime() - t0) / 1_000_000.0);
            }
        }
    }

    // ======================================================================
    // 7) DEMO
    // ======================================================================

    public static void main(String[] args) {
        Orchestrator orch = new Orchestrator();
        BudgetGuard budget = new BudgetGuard(0.05, 20_000);

        List<String> prompts = List.of(
                "What is the capital of France?",
                "What is the capital of France?",          // exact hit
                "Capital of France please?",                // semantic hit
                "Diagnose this Python stack trace please.", // expensive
                "Hello, how are you?"                       // cheap
        );
        for (String p : prompts) System.out.println(orch.answer(p, budget));

        System.out.println("\nlatency: " + orch.latency.report());
        System.out.println("exact   hits/misses: " + orch.exact.hits + "/" + orch.exact.misses);
        System.out.println("semantic hits/misses: " + orch.semantic.hits + "/" + orch.semantic.misses);
        System.out.printf("spent: $%.4f  tokens: %d%n", budget.spentUsd, budget.spentTokens);
    }
}

/* ============================================================================
 * PART C — PITFALLS & ANTI-PATTERNS
 * ============================================================================
 * X "We'll optimize cost later."
 * X Semantic cache without an eval set — false matches return wrong answers.
 * X Big LLM as router — defeats the purpose.
 * X No streaming — perceived latency murders trust.
 * X Budgets enforced only in dashboards — by the time you see it, you paid.
 * X Sequential tool calls when independent — virtual threads are free.
 * X Ignoring provider-native prompt cache — single biggest win.
 *
 * ============================================================================
 * PRODUCTION CHECKLIST
 * ============================================================================
 * [ ] Per-request $ and tokens recorded in every trace (Micrometer).
 * [ ] Hard max_$ AND max_tokens enforced in the request path.
 * [ ] Provider-native prompt cache enabled.
 * [ ] Caffeine/Redis exact cache in front of every LLM call.
 * [ ] Semantic cache (if used) gated by eval set + tuned threshold.
 * [ ] Model router with measured cheap-vs-expensive win rate.
 * [ ] Streaming end-to-end (Spring WebFlux SSE).
 * [ ] Independent tool calls run on virtual threads in parallel.
 * [ ] Per-tenant $ budgets; degrade gracefully on exceed.
 * [ ] p50/p95/p99 latency dashboards + regression alerts.
 *
 * ============================================================================
 * FURTHER READING
 * ============================================================================
 * - OpenAI prompt caching docs; Anthropic prompt caching cookbook
 * - Caffeine cache (github.com/ben-manes/caffeine)
 * - Micrometer metrics + OpenTelemetry Java agent
 * - LiteLLM / Portkey / Helicone gateway docs
 * ============================================================================
 */
