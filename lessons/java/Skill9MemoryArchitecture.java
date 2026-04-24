/* ============================================================================
 * SKILL 9 — MEMORY ARCHITECTURE (Java)
 * ============================================================================
 *
 * READ skill_9_memory_architecture.py for the full theory.
 *
 *
 * PART A — THEORY (CONDENSED)
 * ============================================================================
 * Four memory tiers every production agent should separate:
 *
 *   ┌─────────────────────────────────────────────────────────────────────┐
 *   │ WORKING     │ current turn's scratchpad │ one request │ in-process  │
 *   │ EPISODIC    │ raw conversation history  │ days–months │ append log  │
 *   │ SEMANTIC    │ distilled facts about user│ "forever"   │ vector + KV │
 *   │ PROCEDURAL  │ how-to / learned routines │ "forever"   │ versioned KV│
 *   └─────────────────────────────────────────────────────────────────────┘
 *
 * Two background jobs:
 *   - CONSOLIDATION  episodic → semantic (summarize + dedupe + resolve).
 *   - REFLECTION     episodic → procedural (save successful workflows).
 *
 * Forgetting (TTL, decay, hard delete) is non-negotiable for cost AND for
 * GDPR / CCPA / EU AI Act (enforceable Aug 2026).
 *
 *
 * PART B — JVM-SPECIFIC PRACTICAL APPLICATIONS
 * ============================================================================
 *
 * STACK CHOICES (Apr 2026)
 * ------------------------
 * - Storage: Postgres + pgvector (most popular), Redis (working/episodic),
 *   Qdrant / Weaviate Java clients, Pinecone Java client.
 * - Frameworks:
 *     LangChain4j ChatMemory + EmbeddingStore — covers working + episodic + semantic.
 *     Spring AI ChatMemory + VectorStore       — same shape, Spring-native.
 *     Letta / Mem0 — managed services; call over HTTP from any Java app.
 * - JPA/Hibernate + @SoftDelete is the simplest GDPR-safe episodic store.
 *
 * WHY JAVA WINS HERE
 * ------------------
 * - Strong typing makes the four tiers obvious in code (separate repositories).
 * - Spring Data + JPA gives you per-tenant isolation via @TenantId for free.
 * - Quartz / Spring @Scheduled — natural homes for consolidation jobs.
 * - Virtual threads (JDK 21+) let consolidation run for many users in parallel.
 *
 * GDPR / CCPA / EU AI ACT CHECKLIST
 * ---------------------------------
 * Build forgetUser(userId) and exportUser(userId) on the FACADE first; the
 * tier implementations must support both.
 *
 *
 * CODE WALKTHROUGH BELOW
 * ============================================================================
 * Stdlib-only mirror of the Python file:
 *   1) WorkingMemory / EpisodicMemory / SemanticMemory / ProceduralMemory
 *   2) consolidate(...)         — toy episodic → semantic
 *   3) MemoryManager facade with forget(userId) and export(userId)
 * ============================================================================
 */

import java.util.*;
import java.util.stream.Collectors;

public class Skill9MemoryArchitecture {

    // ======================================================================
    // 1) WORKING MEMORY — per-request scratchpad. Dies with the request.
    // ======================================================================

    public static class WorkingMemory {
        private final Map<String, Object> scratch = new HashMap<>();
        public void put(String k, Object v) { scratch.put(k, v); }
        public Object get(String k)         { return scratch.get(k); }
    }

    // ======================================================================
    // 2) EPISODIC MEMORY — append-only log; TTL-based eviction.
    // ======================================================================

    public static final class Episode {
        public final String userId, role, text;
        public final long tsMs;
        public long episodeId;
        public Episode(String userId, String role, String text) {
            this.userId = userId; this.role = role; this.text = text;
            this.tsMs = System.currentTimeMillis();
        }
    }

    public static class EpisodicMemory {
        private final long ttlMs;
        private final List<Episode> log = new ArrayList<>();
        private long nextId = 1;
        public EpisodicMemory(long ttlMs) { this.ttlMs = ttlMs; }

        public long append(Episode e) {
            e.episodeId = nextId++;
            log.add(e);
            return e.episodeId;
        }

        public List<Episode> recent(String userId, int n) {
            long cutoff = System.currentTimeMillis() - ttlMs;
            List<Episode> filtered = log.stream()
                    .filter(e -> e.userId.equals(userId) && e.tsMs >= cutoff)
                    .collect(Collectors.toList());
            int from = Math.max(0, filtered.size() - n);
            return filtered.subList(from, filtered.size());
        }

        public int evictExpired() {
            long cutoff = System.currentTimeMillis() - ttlMs;
            int before = log.size();
            log.removeIf(e -> e.tsMs < cutoff);
            return before - log.size();
        }

        public int forgetUser(String userId) {
            int before = log.size();
            log.removeIf(e -> e.userId.equals(userId));
            return before - log.size();
        }
    }

    // ======================================================================
    // 3) SEMANTIC MEMORY — distilled facts, decay-weighted, with provenance.
    // ======================================================================

    public static final class Fact {
        public final String userId, key;
        public String value;
        public double confidence;
        public long lastSeenMs;
        public final List<Long> sourceEpisodeIds = new ArrayList<>();

        public Fact(String userId, String key, String value, double confidence) {
            this.userId = userId; this.key = key; this.value = value;
            this.confidence = confidence;
            this.lastSeenMs = System.currentTimeMillis();
        }
    }

    public static class SemanticMemory {
        private final double halfLifeMs;
        private final Map<String, Fact> facts = new HashMap<>();        // key = userId|key

        public SemanticMemory(double halfLifeDays) {
            this.halfLifeMs = halfLifeDays * 86_400_000.0;
        }
        private static String k(String u, String k) { return u + "|" + k; }

        public void upsert(Fact f) {
            String key = k(f.userId, f.key);
            Fact existing = facts.get(key);
            if (existing != null && existing.value.equals(f.value)) {
                existing.confidence = Math.min(1.0, existing.confidence + 0.2);
                existing.lastSeenMs = System.currentTimeMillis();
                existing.sourceEpisodeIds.addAll(f.sourceEpisodeIds);
            } else {
                if (existing != null) f.sourceEpisodeIds.addAll(0, existing.sourceEpisodeIds);
                facts.put(key, f);
            }
        }

        public List<Fact> getAll(String userId) {
            long now = System.currentTimeMillis();
            List<Fact> out = new ArrayList<>();
            for (Fact f : facts.values()) {
                if (!f.userId.equals(userId)) continue;
                double age = now - f.lastSeenMs;
                double decayed = f.confidence * Math.pow(0.5, age / halfLifeMs);
                if (decayed >= 0.1) out.add(f);
            }
            return out;
        }

        public int forgetUser(String userId) {
            List<String> ks = facts.keySet().stream()
                    .filter(k -> k.startsWith(userId + "|")).toList();
            ks.forEach(facts::remove);
            return ks.size();
        }
    }

    // ======================================================================
    // 4) PROCEDURAL MEMORY — versioned recipes saved by reflection.
    // ======================================================================

    public static final class Procedure {
        public final String userId, name;
        public final List<String> steps;
        public int version = 1;
        public int successCount = 0;
        public Procedure(String userId, String name, List<String> steps) {
            this.userId = userId; this.name = name; this.steps = steps;
        }
        @Override public String toString() {
            return "Procedure(" + name + " v" + version + " ok=" + successCount + " steps=" + steps + ")";
        }
    }

    public static class ProceduralMemory {
        private final Map<String, Procedure> procs = new HashMap<>();
        private static String k(String u, String n) { return u + "|" + n; }

        public void save(Procedure p) {
            String key = k(p.userId, p.name);
            Procedure prev = procs.get(key);
            if (prev != null) { p.version = prev.version + 1; p.successCount = prev.successCount; }
            procs.put(key, p);
        }
        public void recordSuccess(String userId, String name) {
            Procedure p = procs.get(k(userId, name));
            if (p != null) p.successCount++;
        }
        public Procedure lookup(String userId, String name) { return procs.get(k(userId, name)); }
        public int forgetUser(String userId) {
            List<String> ks = procs.keySet().stream()
                    .filter(x -> x.startsWith(userId + "|")).toList();
            ks.forEach(procs::remove);
            return ks.size();
        }
        public Collection<Procedure> all() { return procs.values(); }
    }

    // ======================================================================
    // 5) CONSOLIDATION — episodic → semantic. Real systems use an LLM here.
    // ======================================================================

    public static int consolidate(String userId, EpisodicMemory ep, SemanticMemory sem) {
        int count = 0;
        String[][] patterns = {
                {"i prefer ",            "preference"},
                {"i live in ",            "city"},
                {"i am allergic to ",    "allergy"}
        };
        for (Episode e : ep.recent(userId, 200)) {
            if (!"user".equals(e.role)) continue;
            String text = e.text.toLowerCase();
            for (String[] p : patterns) {
                int idx = text.indexOf(p[0]);
                if (idx >= 0) {
                    String rest = text.substring(idx + p[0].length());
                    String value = rest.split("\\.")[0].trim();
                    Fact f = new Fact(userId, p[1], value, 1.0);
                    f.sourceEpisodeIds.add(e.episodeId);
                    sem.upsert(f);
                    count++;
                }
            }
        }
        return count;
    }

    // ======================================================================
    // 6) FACADE — single entry point; routes by tier; GDPR endpoints.
    // ======================================================================

    public static class MemoryManager {
        public final WorkingMemory     working    = new WorkingMemory();
        public final EpisodicMemory    episodic   = new EpisodicMemory(90L * 24 * 3600 * 1000);
        public final SemanticMemory    semantic   = new SemanticMemory(60.0);
        public final ProceduralMemory  procedural = new ProceduralMemory();

        public Map<String, Integer> forget(String userId) {
            return Map.of(
                    "episodic",   episodic.forgetUser(userId),
                    "semantic",   semantic.forgetUser(userId),
                    "procedural", procedural.forgetUser(userId)
            );
        }

        public Map<String, Object> export(String userId) {
            return Map.of(
                    "episodes",   episodic.recent(userId, 10_000).stream()
                                          .map(e -> Map.of("id", e.episodeId, "role", e.role,
                                                            "text", e.text, "ts", e.tsMs))
                                          .toList(),
                    "facts",      semantic.getAll(userId).stream()
                                          .map(f -> Map.of("key", f.key, "value", f.value,
                                                            "conf", f.confidence,
                                                            "src", f.sourceEpisodeIds))
                                          .toList(),
                    "procedures", procedural.all().stream()
                                          .filter(p -> p.userId.equals(userId))
                                          .map(Procedure::toString).toList()
            );
        }
    }

    // ======================================================================
    // 7) DEMO
    // ======================================================================

    public static void main(String[] args) {
        MemoryManager mm = new MemoryManager();
        String uid = "user-42";

        for (String text : List.of(
                "I prefer metric units.",
                "I live in Bengaluru.",
                "I am allergic to peanuts.",
                "What's the weather?")) {
            mm.episodic.append(new Episode(uid, "user", text));
        }

        int n = consolidate(uid, mm.episodic, mm.semantic);
        System.out.println("consolidated " + n + " facts");

        System.out.println("semantic facts now:");
        for (Fact f : mm.semantic.getAll(uid)) {
            System.out.printf("  - %s=%s  conf=%.2f  src=%s%n",
                    f.key, f.value, f.confidence, f.sourceEpisodeIds);
        }

        mm.procedural.save(new Procedure(uid, "file_expense",
                List.of("open form", "attach receipt", "submit")));
        mm.procedural.recordSuccess(uid, "file_expense");
        System.out.println("procedure: " + mm.procedural.lookup(uid, "file_expense"));

        System.out.println("forget result: " + mm.forget(uid));
        System.out.println("after forget — facts: " + mm.semantic.getAll(uid));
    }
}

/* ============================================================================
 * PART C — PITFALLS & ANTI-PATTERNS
 * ============================================================================
 * X One giant vector index for "all memory" — yesterday's typo out-ranks
 *   today's preference.
 * X Consolidating without provenance — cannot explain a stored fact.
 * X Append-only semantic memory — contradictions accumulate.
 * X No TTL or decay — costs grow linearly forever.
 * X Bolt-on forgetUser() after launch — provenance lost during consolidation.
 * X PII in embeddings without justification.
 *
 * ============================================================================
 * PRODUCTION CHECKLIST
 * ============================================================================
 * [ ] Four tiers as separate repositories / tables.
 * [ ] Episodic append-only with TTL eviction job.
 * [ ] Semantic facts have provenance + decay weighting.
 * [ ] Consolidation runs on a schedule and resolves contradictions.
 * [ ] forgetUser(userId) deletes from EVERY tier; tested in CI.
 * [ ] exportUser(userId) returns machine-readable, complete memory.
 * [ ] Per-tenant isolation enforced at storage layer (RLS / @TenantId).
 * [ ] PII in embeddings justified and documented.
 * [ ] Per-tier size + query latency dashboards (Micrometer).
 * [ ] User-facing "memory inspector" UI.
 *
 * ============================================================================
 * FURTHER READING
 * ============================================================================
 * - LangChain4j ChatMemory + EmbeddingStore docs
 * - Spring AI ChatMemory + VectorStore docs
 * - mem0.ai, getzep.com, letta.com
 * - "MemGPT: Towards LLMs as Operating Systems" (Packer et al., 2023)
 * ============================================================================
 */
