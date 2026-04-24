/* ============================================================================
 * SKILL 12 — GOVERNANCE, PRIVACY & COMPLIANCE (Java)
 * ============================================================================
 *
 * READ skill_12_governance_compliance.py for full theory.
 *
 *
 * PART A — THEORY (CONDENSED)
 * ============================================================================
 * 2026 legal landscape: EU AI Act (high-risk obligations enforceable Aug
 * 2026), Colorado AI Act (Feb 2026), GDPR/CCPA, NIST AI RMF.
 *
 * You must produce, on demand:
 *   1. Risk classification per use case.
 *   2. Data inventory.
 *   3. Audit logs for every consequential decision.
 *   4. Model card per model dependency.
 *   5. forget(user) + export(user) endpoints that work.
 *
 * Risk tiers: PROHIBITED / HIGH / LIMITED / MINIMAL.
 *
 *
 * PART B — JVM-SPECIFIC PRACTICAL APPLICATIONS
 * ============================================================================
 * Stack (Apr 2026):
 *   - Audit storage: AWS QLDB Java SDK, Azure Immutable Blob, GCP BigQuery
 *     immutable views, Hyperledger Besu.
 *   - Policy engine: Open Policy Agent (OPA) via opa-java, AWS Cedar Java SDK.
 *   - Secrets/KMS:   HashiCorp Vault Java client, AWS KMS, GCP KMS.
 *   - DSAR tooling:  OneTrust, Ketch, Transcend (REST APIs).
 *
 * Java + Spring strengths:
 *   - JPA + @SoftDelete makes "right to erasure" tractable.
 *   - Spring Security + @PreAuthorize maps cleanly to per-tier policy.
 *   - Spring Boot Actuator + Micrometer exposes governance metrics.
 *
 *
 * CODE WALKTHROUGH BELOW
 * ============================================================================
 *   1) RiskTier enum + classify()
 *   2) AuditLog (append-only, hash-chained)
 *   3) PolicyEngine (allow / requires_review / requires_disclosure)
 *   4) ModelCard record
 *   5) governedCall(...) wrapper
 * ============================================================================
 */

import java.security.MessageDigest;
import java.time.Instant;
import java.util.*;
import java.util.function.Function;

public class Skill12GovernanceCompliance {

    public enum RiskTier { PROHIBITED, HIGH, LIMITED, MINIMAL }

    public static RiskTier classify(String useCase) {
        String uc = useCase.toLowerCase();
        if (uc.contains("social_score") || uc.contains("manipulate") || uc.contains("subliminal"))
            return RiskTier.PROHIBITED;
        for (String w : List.of("loan", "credit", "hire", "diagnos", "sentenc"))
            if (uc.contains(w)) return RiskTier.HIGH;
        for (String w : List.of("chat", "summari", "draft", "translate"))
            if (uc.contains(w)) return RiskTier.LIMITED;
        return RiskTier.MINIMAL;
    }

    // ======================================================================
    // AUDIT LOG — append-only, hash-chained.
    // ======================================================================

    public static final class AuditEntry {
        public final String decisionId, userIdHash, ts, releaseId, riskTier,
                            inputSummary, decision, rationale;
        public final String humanReview, appealUrl;
        public String prevHash;
        public String thisHash;

        public AuditEntry(String decisionId, String userIdHash, String ts,
                          String releaseId, String riskTier, String inputSummary,
                          String decision, String rationale,
                          String humanReview, String appealUrl) {
            this.decisionId = decisionId; this.userIdHash = userIdHash; this.ts = ts;
            this.releaseId = releaseId; this.riskTier = riskTier;
            this.inputSummary = inputSummary; this.decision = decision;
            this.rationale = rationale; this.humanReview = humanReview;
            this.appealUrl = appealUrl;
        }

        public String computeHash() {
            String body = String.join("|", decisionId, userIdHash, ts, releaseId,
                    riskTier, inputSummary, decision, rationale,
                    String.valueOf(humanReview), String.valueOf(appealUrl), prevHash);
            try {
                byte[] d = MessageDigest.getInstance("SHA-256").digest(body.getBytes());
                StringBuilder sb = new StringBuilder();
                for (byte b : d) sb.append(String.format("%02x", b));
                return sb.toString();
            } catch (Exception e) { throw new RuntimeException(e); }
        }
    }

    public static class AuditLog {
        private final List<AuditEntry> entries = new ArrayList<>();
        public AuditEntry append(AuditEntry e) {
            e.prevHash = entries.isEmpty() ? "GENESIS" : entries.get(entries.size() - 1).thisHash;
            e.thisHash = e.computeHash();
            entries.add(e);
            return e;
        }
        public boolean verify() {
            String prev = "GENESIS";
            for (AuditEntry e : entries) {
                if (!e.prevHash.equals(prev)) return false;
                if (!e.thisHash.equals(e.computeHash())) return false;
                prev = e.thisHash;
            }
            return true;
        }
        public int size() { return entries.size(); }
    }

    static String hashUser(String userId) {
        try {
            byte[] d = MessageDigest.getInstance("SHA-256").digest(("salt:" + userId).getBytes());
            StringBuilder sb = new StringBuilder();
            for (int i = 0; i < 8; i++) sb.append(String.format("%02x", d[i]));
            return sb.toString();
        } catch (Exception e) { throw new RuntimeException(e); }
    }

    // ======================================================================
    // POLICY ENGINE
    // ======================================================================

    public record PolicyDecision(boolean allow, boolean requiresHumanReview,
                                 boolean requiresDisclosure, String reason) {}

    public static class PolicyEngine {
        public PolicyDecision evaluate(RiskTier tier) {
            return switch (tier) {
                case PROHIBITED -> new PolicyDecision(false, false, false, "prohibited use case");
                case HIGH       -> new PolicyDecision(true, true, true, "high-risk: human in loop");
                case LIMITED    -> new PolicyDecision(true, false, true, "limited-risk: AI disclosure required");
                case MINIMAL    -> new PolicyDecision(true, false, false, "minimal-risk");
            };
        }
    }

    // ======================================================================
    // MODEL CARD
    // ======================================================================

    public record ModelCard(
            String modelId, String provider,
            List<String> intendedUses, List<String> outOfScope,
            String trainingDataSummary, List<String> knownLimitations,
            Map<String, Double> evalMetrics, String contact
    ) {}

    public static final ModelCard SAMPLE_CARD = new ModelCard(
            "cheap-7b", "ExampleCorp",
            List.of("chat", "summarization"),
            List.of("medical advice", "legal advice", "credit decisions"),
            "Public web text (CommonCrawl-2024-Q4) + licensed code.",
            List.of("English-biased", "post-cutoff knowledge gap",
                    "occasional factual errors on niche topics"),
            Map.of("mmlu", 0.62, "truthfulqa", 0.41),
            "responsibility@example.com"
    );

    // ======================================================================
    // GOVERNED CALL — wraps every agent path.
    // ======================================================================

    public record GovernedRequest(String userId, String useCase,
                                  String inputSummary, String releaseId) {}

    public record GovernedResponse(boolean allowed, String decisionId,
                                   String decision, String disclosure,
                                   boolean needsReview) {}

    public static GovernedResponse governedCall(
            GovernedRequest req,
            Function<GovernedRequest, Map.Entry<String, String>> agentFn,
            PolicyEngine policy,
            AuditLog audit,
            Function<GovernedRequest, Boolean> approve) {

        RiskTier tier = classify(req.useCase());
        PolicyDecision pd = policy.evaluate(tier);

        String decisionId = UUID.randomUUID().toString();
        String userHash = hashUser(req.userId());
        String ts = Instant.now().toString();

        if (!pd.allow()) {
            audit.append(new AuditEntry(decisionId, userHash, ts, req.releaseId(),
                    tier.name(), req.inputSummary(),
                    "REFUSED", pd.reason(), null, "https://example.com/appeal"));
            return new GovernedResponse(false, decisionId, "REFUSED", pd.reason(), false);
        }

        String reviewer = null, decision, rationale;
        if (pd.requiresHumanReview()) {
            if (approve == null || !approve.apply(req)) {
                decision = "ESCALATED"; rationale = "awaiting human reviewer";
            } else {
                reviewer = "reviewer-1";
                var r = agentFn.apply(req);
                decision = r.getKey(); rationale = r.getValue();
            }
        } else {
            var r = agentFn.apply(req);
            decision = r.getKey(); rationale = r.getValue();
        }

        audit.append(new AuditEntry(decisionId, userHash, ts, req.releaseId(),
                tier.name(), req.inputSummary(), decision, rationale, reviewer,
                tier == RiskTier.HIGH ? "https://example.com/appeal" : null));

        String disclosure = pd.requiresDisclosure() ? "🤖 You are interacting with an AI." : null;
        return new GovernedResponse(true, decisionId, decision, disclosure, pd.requiresHumanReview());
    }

    // ======================================================================
    // DEMO
    // ======================================================================

    public static void main(String[] args) {
        AuditLog audit = new AuditLog();
        PolicyEngine policy = new PolicyEngine();

        Function<GovernedRequest, Map.Entry<String, String>> fakeAgent =
                r -> Map.entry("approve", "matched policy for " + r.useCase());

        System.out.println("MINIMAL  → " + governedCall(
                new GovernedRequest("u1", "summarize_email", "<redacted>", "rel-1"),
                fakeAgent, policy, audit, null));

        System.out.println("LIMITED  → " + governedCall(
                new GovernedRequest("u2", "chat_support", "<redacted>", "rel-1"),
                fakeAgent, policy, audit, null));

        System.out.println("HIGH no-review  → " + governedCall(
                new GovernedRequest("u3", "loan_decision", "<redacted>", "rel-1"),
                fakeAgent, policy, audit, null));

        System.out.println("HIGH approved   → " + governedCall(
                new GovernedRequest("u3", "loan_decision", "<redacted>", "rel-1"),
                fakeAgent, policy, audit, r -> true));

        System.out.println("PROHIBITED      → " + governedCall(
                new GovernedRequest("u4", "social_score_citizen", "<redacted>", "rel-1"),
                fakeAgent, policy, audit, null));

        System.out.println("\nAudit chain valid? " + audit.verify());
        System.out.println("Audit entries: " + audit.size());
        System.out.println("\nModel card: " + SAMPLE_CARD.modelId() + " | " + SAMPLE_CARD.provider()
                + "  out_of_scope=" + SAMPLE_CARD.outOfScope());
    }
}

/* ============================================================================
 * PART C — PITFALLS & ANTI-PATTERNS
 * ============================================================================
 * X Treating governance as a doc folder — must be in code paths.
 * X Logging raw user input in audit (= PII leak).
 * X Mutable audit logs.
 * X One risk tier for the whole app.
 * X No appeal path for HIGH-risk decisions.
 * X Model cards not reviewed for YOUR use of the model.
 *
 * ============================================================================
 * PRODUCTION CHECKLIST
 * ============================================================================
 * [ ] Every endpoint has a documented RiskTier.
 * [ ] Audit log append-only, hash-chained or vendor-immutable.
 * [ ] Audit entries store summaries, not raw inputs.
 * [ ] HIGH-risk decisions require human review + provide appeal URL.
 * [ ] LIMITED-risk responses include AI disclosure.
 * [ ] forget(user) + export(user) endpoints exist (Skill 9).
 * [ ] Model cards committed and reviewed for every model.
 * [ ] Data inventory current.
 * [ ] Annual access review of audit log readers.
 * [ ] Quarterly DSAR fire drill.
 * ============================================================================
 */
