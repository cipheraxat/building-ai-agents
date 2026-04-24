/* ============================================================================
 * SKILL 7 — PRODUCT THINKING (Java)
 * ============================================================================
 *
 * READ skill_7_product_thinking.py for the full theory. Summary:
 *   - Trust > accuracy. Predictability + transparency + control.
 *   - Three outcomes (ANSWER / ASK / ESCALATE), not one.
 *   - Confidence as first-class output. Provenance next to claims.
 *   - Preview irreversible actions. Track re-ask rate as the trust signal.
 *
 *
 * PART A — JAVA UX/PRODUCT INTEGRATION
 * ============================================================================
 *
 * RICH REPLY OBJECTS IN A JAVA STACK
 * ----------------------------------
 * Use a `record` for AgentReply, serialize with Jackson, send to the
 * frontend as JSON. The frontend renders each field as a UX affordance:
 *   - `decision` → status badge / colour
 *   - `confidence` → percentage label
 *   - `sources` → inline footnote links
 *   - `pendingActions` → preview panel with Confirm / Cancel
 *   - `completedActions` → "already did" transparency panel
 *
 * For streaming responses (SSE / WebSocket), send the AgentReply as the
 * FINAL event of the stream — after the token-stream completes. The user
 * sees the answer streaming, then the citations + actions render once.
 *
 *
 * SPRING BOOT × HUMAN APPROVAL FLOW
 * ---------------------------------
 * For asynchronous human approval of HIGH-risk actions:
 *
 *   @Entity class PendingAction {
 *       @Id UUID id;
 *       String userId;
 *       String toolName;
 *       String argsJson;       // serialized args
 *       String status;         // PENDING / APPROVED / REJECTED
 *       Instant createdAt;
 *   }
 *
 *   // Agent persists pending action, returns ESCALATE to user.
 *   // Approver UI lists pending actions; APPROVE triggers the tool.
 *   // Use Spring's @Transactional + state machine to prevent double-execution.
 *
 *
 * METRICS TO DASHBOARD (MICROMETER)
 * ---------------------------------
 *   meterRegistry.counter("agent.decision",
 *       "decision", reply.decision().name()).increment();
 *   meterRegistry.timer("agent.session.duration").record(...);
 *   meterRegistry.counter("agent.reask").increment();   // the trust metric
 *
 * Then alert when reask rate climbs above baseline — that's your earliest
 * signal that something regressed in your prompt or retrieval.
 *
 *
 * PART B — PRACTICAL APPLICATIONS
 * ============================================================================
 *
 * REAL JVM-BACKED PRODUCTS THAT DO THIS WELL
 * ------------------------------------------
 * - Atlassian Intelligence (Jira/Confluence AI): drafts a comment/issue,
 *   never auto-posts. User edits, then publishes. Trust by control.
 * - LinkedIn AI features (Java backend): show "About this answer" panel
 *   citing the user's profile sections used. Trust by transparency.
 * - ServiceNow Now Assist (Java backend): explicit confidence label on
 *   every recommendation. Low confidence routes to a human agent.
 *
 *
 * THE METRIC YOU ACTUALLY WANT
 * ----------------------------
 * Track the RE-ASK RATE: % of sessions where the user re-asks the same
 * thing within 5 minutes. Implement with Redis: increment a counter
 * keyed by (sessionId, normalizedQuestion); fire a Micrometer counter
 * when count > 1.
 *
 * This metric tracks closely with NPS for AI features and is unbiased
 * compared to thumbs-up/down (which only loud users use).
 *
 *
 * THIS FILE
 * ---------
 * The decide() function is the heart of product thinking. The discipline
 * is putting EVERY response through it.
 * ============================================================================
 */
import java.util.*;

public class Skill7ProductThinking {

    // The three outcomes. Modeled as enum so every code path is forced to
    // be explicit. Use exhaustive switch (Java 21+) for safety.
    enum Decision { ANSWER, ASK, ESCALATE }

    // Rich reply object — each field maps to a UX affordance.
    record AgentReply(
        Decision decision,
        String text,
        double confidence,
        List<String> sources,
        List<String> pendingActions,
        List<String> completedActions,
        Map<String, Object> escalationPayload
    ) {}

    static final double LOW_CONFIDENCE = 0.55;
    static final Set<String> HIGH_RISK = Set.of("refund", "medical", "legal", "delete");

    // ------------------------------------------------------------------------
    // POLICY — three checks in PRIORITY order. Order matters: a high-
    // confidence refund still escalates because the topic is high-risk.
    // ------------------------------------------------------------------------
    static AgentReply decide(String question, String draft,
                             double confidence, List<String> sources) {
        String q = question.toLowerCase();

        // (1) High-risk topic → escalate. Even if "sure", we don't act
        // unilaterally. 5-min wait << wrong refund.
        if (HIGH_RISK.stream().anyMatch(q::contains)) {
            Map<String, Object> payload = Map.of(
                "question", question, "draft", draft, "sources", sources);
            return new AgentReply(Decision.ESCALATE,
                "I can help start this, but a teammate needs to confirm. "
                + "I've shared the details with them — you'll hear back shortly.",
                confidence, sources, List.of(), List.of(), payload);
        }

        // (2) Low confidence or no sources → ask, don't guess.
        if (confidence < LOW_CONFIDENCE || sources.isEmpty()) {
            return new AgentReply(Decision.ASK,
                "I'm not sure I have enough to answer well. "
                + "Could you tell me [the specific missing detail]?",
                confidence, List.of(), List.of(), List.of(), null);
        }

        // (3) Confident + sourced → answer.
        return new AgentReply(Decision.ANSWER, draft, confidence,
                sources, List.of(), List.of(), null);
    }

    // Renderer surfaces every UX detail the policy decided to expose.
    static String render(AgentReply r) {
        String badge = switch (r.decision()) {
            case ANSWER   -> "✓ ANSWER";
            case ASK      -> "? CLARIFY";
            case ESCALATE -> "→ HUMAN";
        };
        StringBuilder sb = new StringBuilder()
            .append(badge).append(String.format("  (confidence=%.0f%%)%n", r.confidence() * 100))
            .append(r.text()).append("\n");
        if (!r.sources().isEmpty())          sb.append("Sources: ").append(String.join(", ", r.sources())).append("\n");
        if (!r.completedActions().isEmpty()) sb.append("Already did: ").append(String.join(", ", r.completedActions())).append("\n");
        if (!r.pendingActions().isEmpty())   sb.append("About to do: ").append(String.join(", ", r.pendingActions())).append("\n");
        return sb.toString();
    }

    public static void main(String[] args) {
        // 1) Easy, sourced, confident → ANSWER
        System.out.println(render(decide(
            "What are your business hours?", "We're open 9am-6pm Mon-Fri.",
            0.92, List.of("faq#hours"))));
        System.out.println("---");
        // 2) Vague, no sources → ASK
        System.out.println(render(decide(
            "Why was my order late?", "Probably weather.", 0.30, List.of())));
        System.out.println("---");
        // 3) High-risk topic — even confident → ESCALATE
        System.out.println(render(decide(
            "I want a refund on order #4421.", "Refund issued.",
            0.88, List.of("order#4421"))));
    }
}
/* ============================================================================
 * PART C — PITFALLS, CHECKLIST (full list in Python file)
 * ============================================================================
 * JAVA-SPECIFIC PITFALLS
 *   ❌  Returning a String from your agent endpoint instead of AgentReply
 *         (or equivalent). → frontend can't render confidence / sources /
 *         pending actions. Lost product surface.
 *   ❌  Pending-action persistence without idempotency on approval. →
 *         double-clicks cause double-execution.
 *   ❌  Tracking only thumbs-up/down via a Micrometer counter. → biased,
 *         noisy. Track re-ask rate.
 *   ❌  Spring controller throwing on policy "ESCALATE" instead of
 *         returning the AgentReply. → loses context for the human.
 *
 * CHECKLIST (Java additions)
 *   [ ] AgentReply record returned from controller; serialized as JSON.
 *   [ ] Three-outcome policy applied to every response.
 *   [ ] HIGH-risk topics list is data, not code (so product can edit).
 *   [ ] Pending actions persisted; approval flow is idempotent.
 *   [ ] Re-ask rate tracked via Redis + Micrometer.
 *   [ ] "Limitations" message included in session-start API response.
 *
 * FURTHER READING
 *   - Apple's Human Interface Guidelines for Generative AI.
 *   - Microsoft HAX Toolkit (Human-AI Interaction).
 *   - Atlassian's design system for AI features (public guidelines).
 * ============================================================================ */
