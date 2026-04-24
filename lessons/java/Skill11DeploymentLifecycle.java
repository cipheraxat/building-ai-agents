/* ============================================================================
 * SKILL 11 — DEPLOYMENT & LIFECYCLE (Java)
 * ============================================================================
 *
 * READ skill_11_deployment_lifecycle.py for full theory.
 *
 *
 * PART A — THEORY (CONDENSED)
 * ============================================================================
 * Treat prompts/models/tools/eval-sets as first-class deployable artifacts:
 * versioned in a registry, promoted through stages, gated by eval, instantly
 * rollback-able. Pin DATED model snapshots, not moving aliases.
 *
 * Lifecycle: dev → staging → canary (1–10%) → prod.
 * Sticky-per-user routing so users never see "flip-flop" answers.
 *
 *
 * PART B — JVM-SPECIFIC PRACTICAL APPLICATIONS
 * ============================================================================
 * Stack choices (Apr 2026):
 *   - Prompt registries: LangSmith Hub, Langfuse, Helicone Prompts (HTTP).
 *   - Feature flags:     LaunchDarkly Java SDK, Unleash, Statsig.
 *   - Model gateways:    LiteLLM (sidecar), Portkey.
 *   - CI eval:           promptfoo / DeepEval invoked from Maven/Gradle.
 *
 * Java fits this skill naturally:
 *   - Records make Release/PromptVersion immutable by construction.
 *   - Spring Boot @ConfigurationProperties + Spring Cloud Config for
 *     hot-reload of model snapshot pin.
 *   - Existing JVM canary infra (Istio, Linkerd, Spinnaker) wraps this layer.
 *
 *
 * CODE WALKTHROUGH BELOW
 * ============================================================================
 *   1) PromptRegistry / PromptVersion
 *   2) Release (immutable bundle)
 *   3) EvalGate
 *   4) CanaryRouter (sticky per user_id)
 *   5) Deployer (stage / ramp / promote / rollback)
 * ============================================================================
 */

import java.security.MessageDigest;
import java.util.*;
import java.util.function.Function;

public class Skill11DeploymentLifecycle {

    // ======================================================================
    // 1) PROMPT REGISTRY
    // ======================================================================

    public record PromptVersion(String name, int version, String text, String checksum) {
        public static PromptVersion of(String name, int version, String text) {
            try {
                MessageDigest md = MessageDigest.getInstance("SHA-256");
                byte[] d = md.digest(text.getBytes());
                StringBuilder sb = new StringBuilder();
                for (int i = 0; i < 6; i++) sb.append(String.format("%02x", d[i]));
                return new PromptVersion(name, version, text, sb.toString());
            } catch (Exception e) { throw new RuntimeException(e); }
        }
    }

    public static class PromptRegistry {
        private final Map<String, List<PromptVersion>> byName = new HashMap<>();
        public PromptVersion publish(String name, String text) {
            List<PromptVersion> list = byName.computeIfAbsent(name, k -> new ArrayList<>());
            PromptVersion pv = PromptVersion.of(name, list.size() + 1, text);
            list.add(pv);
            return pv;
        }
        public PromptVersion get(String name, int version) {
            return byName.getOrDefault(name, List.of()).get(version - 1);
        }
    }

    // ======================================================================
    // 2) RELEASE — immutable bundle. Promote as a unit.
    // ======================================================================

    public record Release(
            String id,
            PromptVersion prompt,
            String model,                                // dated snapshot
            List<Map.Entry<String, String>> toolVersions,
            int evalSetVersion
    ) {}

    // ======================================================================
    // 3) EVAL GATE
    // ======================================================================

    public record EvalReport(double score, int passed, int total) {}

    public static class EvalGate {
        public final double baseline;
        public final double tolerance;
        public EvalGate(double baseline, double tolerance) {
            this.baseline = baseline; this.tolerance = tolerance;
        }
        public Map.Entry<Boolean, String> allow(EvalReport r) {
            if (r.score() + tolerance < baseline)
                return Map.entry(false, String.format("REGRESSION %.3f < %.3f", r.score(), baseline));
            return Map.entry(true, String.format("OK %.3f ≥ %.3f", r.score(), baseline - tolerance));
        }
    }

    // ======================================================================
    // 4) CANARY ROUTER — sticky per user_id via SHA-256 bucket.
    // ======================================================================

    public static class CanaryRouter {
        public Release stable;
        public Release candidate;
        public int percent = 0;
        public CanaryRouter(Release stable) { this.stable = stable; }

        public Release route(String userId) {
            if (candidate == null || percent == 0) return stable;
            try {
                byte[] d = MessageDigest.getInstance("SHA-256").digest(userId.getBytes());
                int bucket = (((d[0] & 0xff) << 8) | (d[1] & 0xff)) % 100;
                return bucket < percent ? candidate : stable;
            } catch (Exception e) { throw new RuntimeException(e); }
        }
    }

    // ======================================================================
    // 5) DEPLOYER — staged promotion + instant rollback.
    // ======================================================================

    public static class Deployer {
        public final CanaryRouter router;
        public final List<String> history = new ArrayList<>();
        public Deployer(CanaryRouter router) { this.router = router; }

        public String stage(Release candidate, EvalGate gate, Function<Release, EvalReport> evalFn) {
            EvalReport report = evalFn.apply(candidate);
            var allow = gate.allow(report);
            if (!allow.getKey()) {
                history.add("BLOCKED " + candidate.id() + ": " + allow.getValue());
                return "BLOCKED: " + allow.getValue();
            }
            router.candidate = candidate;
            router.percent = 1;
            history.add("CANARY 1% → " + candidate.id() + " (" + allow.getValue() + ")");
            return "CANARY 1% → " + candidate.id();
        }

        public String ramp(int newPercent) {
            if (router.candidate == null) return "no candidate to ramp";
            router.percent = newPercent;
            history.add("RAMP " + newPercent + "% → " + router.candidate.id());
            return "RAMP " + newPercent + "%";
        }

        public String promote() {
            if (router.candidate == null) return "no candidate";
            String old = router.stable.id();
            router.stable = router.candidate;
            router.candidate = null;
            router.percent = 0;
            history.add("PROMOTE → " + router.stable.id() + " (was " + old + ")");
            return "PROMOTE → " + router.stable.id();
        }

        public String rollback() {
            if (router.candidate == null) return "nothing to roll back";
            String cid = router.candidate.id();
            router.candidate = null;
            router.percent = 0;
            history.add("ROLLBACK ← " + cid);
            return "ROLLBACK ← " + cid;
        }
    }

    // ======================================================================
    // 6) DEMO
    // ======================================================================

    public static void main(String[] args) {
        PromptRegistry reg = new PromptRegistry();
        PromptVersion p1 = reg.publish("system", "You are a helpful agent.");
        PromptVersion p2 = reg.publish("system", "You are a helpful agent. Be concise.");

        Release v1 = new Release("rel-1", p1, "gpt-4o-2025-11-20",
                List.of(Map.entry("search", "1.0.0")), 1);
        Release v2 = new Release("rel-2", p2, "gpt-4o-2025-11-20",
                List.of(Map.entry("search", "1.0.0")), 1);

        CanaryRouter router = new CanaryRouter(v1);
        Deployer dep = new Deployer(router);
        EvalGate gate = new EvalGate(0.85, 0.02);

        Function<Release, EvalReport> evalFn =
                r -> new EvalReport(r.id().equals("rel-2") ? 0.88 : 0.85, 88, 100);

        System.out.println(dep.stage(v2, gate, evalFn));
        System.out.println(dep.ramp(10));
        System.out.println(dep.ramp(50));

        for (String uid : List.of("alice", "bob", "carol", "dave")) {
            System.out.println("  " + uid + " → " + router.route(uid).id());
        }
        System.out.println(dep.promote());

        Release v3bad = new Release("rel-3",
                reg.publish("system", "Bad prompt"),
                "gpt-4o-2025-11-20", List.of(Map.entry("search", "1.0.0")), 1);
        System.out.println(dep.stage(v3bad, gate, r -> new EvalReport(0.70, 70, 100)));

        System.out.println("\nAUDIT TRAIL:");
        for (String line : dep.history) System.out.println("  - " + line);
    }
}

/* ============================================================================
 * PART C — PITFALLS & ANTI-PATTERNS
 * ============================================================================
 * X Pinning a moving model alias instead of a dated snapshot.
 * X Editing prompts in code with no version → no rollback, no audit.
 * X Canarying without an eval gate.
 * X Editing the eval set to match the new model's behavior.
 * X Per-request A/B (not sticky per user) → contradictory answers.
 * X Rollback that needs a deploy.
 *
 * ============================================================================
 * PRODUCTION CHECKLIST
 * ============================================================================
 * [ ] Model version is a DATED snapshot in prod config.
 * [ ] Prompts in a registry with version + checksum.
 * [ ] Releases are immutable (record/sealed types).
 * [ ] Eval gate blocks promotion on regression.
 * [ ] Canary sticky per user_id.
 * [ ] Shadow traffic compares candidate vs stable.
 * [ ] Rollback is a single config flip; quarterly fire-drill.
 * [ ] Every served request logs (release_id, prompt_version, model_snapshot).
 * ============================================================================
 */
