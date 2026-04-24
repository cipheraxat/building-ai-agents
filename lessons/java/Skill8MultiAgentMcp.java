/* ============================================================================
 * SKILL 8 — MULTI-AGENT ORCHESTRATION & OPEN PROTOCOLS (MCP / A2A) — Java
 * ============================================================================
 *
 * READ skill_8_multi_agent_mcp.py first for the full theory section.
 *
 *
 * PART A — THEORY (CONDENSED)
 * ============================================================================
 *
 * Three topologies you will choose from:
 *   A) SINGLE AGENT + MCP TOOLS    — default; simplest.
 *   B) SUPERVISOR / SUB-AGENTS     — context isolation, parallelism.
 *   C) SWARM / PEER-TO-PEER (A2A)  — cross-org, dynamic discovery.
 *
 * MCP server exposes three things over JSON-RPC (stdio/SSE/HTTP):
 *   - tools     (actions)
 *   - resources (readable data)
 *   - prompts   (templates)
 *
 *
 * PART B — JVM-SPECIFIC PRACTICAL APPLICATIONS
 * ============================================================================
 *
 * STACK CHOICES YOU'LL FACE (Apr 2026)
 * ------------------------------------
 * - Official MCP Java SDK (modelcontextprotocol/java-sdk) — JSON-RPC server &
 *   client; integrates with Spring AI via spring-ai-mcp-server-spring-boot.
 * - LangChain4j: McpClient + McpToolProvider; auto-registers MCP tools as
 *   AiServices @Tool methods.
 * - Spring AI: McpServerAutoConfiguration — annotate beans with @Tool and
 *   they're exposed as MCP tools.
 * - A2A: google/A2A reference Java implementation (a2a-java); pairs naturally
 *   with Spring WebFlux for streaming task updates.
 *
 * WHY JAVA SHINES FOR MCP
 * -----------------------
 * - Records make tool input/output schemas trivial to declare and validate.
 * - Virtual threads (JDK 21+) let a supervisor fan out to N sub-agents without
 *   thread-pool tuning.
 * - Existing enterprise integrations (JDBC, Kafka, gRPC) become MCP tools
 *   with thin wrappers — minimal new infra.
 *
 * TYPICAL JAVA DEPLOYMENT
 * -----------------------
 * - MCP server: Spring Boot service exposing internal domain over MCP-HTTP.
 * - Supervisor: separate service using LangChain4j AiServices + McpClient.
 * - A2A endpoints: Spring WebFlux SSE for long-running task streaming.
 *
 *
 * CODE WALKTHROUGH BELOW
 * ============================================================================
 * Stdlib-only mirror of the Python file:
 *   1) MCPServer        — register / listTools / callTool.
 *   2) Two specialists  — researcher, writer (rule-based stand-ins for LLMs).
 *   3) Supervisor       — plans steps, enforces step budget, wires outputs.
 * No external deps; runs with `javac` + `java`.
 * ============================================================================
 */

import java.util.*;
import java.util.function.Function;

public class Skill8MultiAgentMcp {

    // ======================================================================
    // 1) MCP-STYLE SERVER  — listTools / callTool. Real MCP wraps in JSON-RPC.
    // ======================================================================

    public record McpTool(
            String name,
            String description,
            Map<String, Object> inputSchema,
            Function<Map<String, Object>, String> handler
    ) {}

    /** Mirrors the MCP {"isError": bool, "content":[{"type":"text","text":...}]} shape. */
    public record CallResult(boolean isError, String text) {}

    public static class McpServer {
        private final String name;
        private final Map<String, McpTool> tools = new LinkedHashMap<>();
        public McpServer(String name) { this.name = name; }

        public void register(McpTool t) { tools.put(t.name(), t); }

        public List<Map<String, Object>> listTools() {
            List<Map<String, Object>> out = new ArrayList<>();
            for (McpTool t : tools.values()) {
                out.add(Map.of(
                        "name", t.name(),
                        "description", t.description(),
                        "input_schema", t.inputSchema()
                ));
            }
            return out;
        }

        public CallResult callTool(String name, Map<String, Object> args) {
            McpTool t = tools.get(name);
            if (t == null) return new CallResult(true, "unknown tool " + name);
            try {
                return new CallResult(false, t.handler().apply(args));
            } catch (RuntimeException e) {                  // tool errors as DATA
                return new CallResult(true, "TOOL_ERROR: " + e.getMessage());
            }
        }
    }

    // ======================================================================
    // 2) SPECIALIST SUB-AGENTS  — each would normally be its own LLM call.
    //    We hand-code the behavior so the file runs offline.
    // ======================================================================

    static String researcherAgent(Map<String, Object> args) {
        String topic = ((String) args.get("topic")).toLowerCase();
        Map<String, String> facts = Map.of(
                "mcp", "MCP is JSON-RPC; tools/list, tools/call, resources/read.",
                "a2a", "A2A standardizes agent discovery via 'agent cards' + tasks."
        );
        return facts.getOrDefault(topic, "no notes on " + topic);
    }

    static String writerAgent(Map<String, Object> args) {
        String notes = (String) args.get("notes");
        String audience = (String) args.getOrDefault("audience", "engineers");
        if (notes == null || notes.isEmpty()) throw new IllegalArgumentException("notes required");
        return "[for " + audience + "] " + Character.toUpperCase(notes.charAt(0)) + notes.substring(1);
    }

    // ======================================================================
    // 3) SUPERVISOR  — the planner. In production this is an LLM with the
    //    MCP tool list in its system prompt; here the plan is hard-coded.
    // ======================================================================

    public record Step(String tool, Map<String, Object> args, String why) {}

    public static class Supervisor {
        private final McpServer server;
        private final int maxSteps;
        public Supervisor(McpServer server, int maxSteps) {
            this.server = server; this.maxSteps = maxSteps;
        }

        List<Step> plan(String userGoal) {
            return List.of(
                    new Step("researcher",
                            new HashMap<>(Map.of("topic", userGoal)),
                            "gather facts before writing"),
                    new Step("writer",
                            new HashMap<>(Map.of("notes", "<from-prev-step>",
                                                  "audience", "execs")),
                            "render notes as a brief")
            );
        }

        public String run(String userGoal) {
            List<Step> steps = plan(userGoal);
            String last = "";
            for (int i = 0; i < steps.size(); i++) {
                if (i >= maxSteps) return "BUDGET_EXCEEDED";
                Step s = steps.get(i);
                Map<String, Object> args = new HashMap<>(s.args());
                // Wire previous output into the placeholder.
                for (var e : args.entrySet()) {
                    if ("<from-prev-step>".equals(e.getValue())) {
                        e.setValue(last);
                    }
                }
                CallResult r = server.callTool(s.tool(), args);
                if (r.isError()) return "FAILED at step " + i + " (" + s.tool() + "): " + r.text();
                last = r.text();
            }
            return last;
        }
    }

    // ======================================================================
    // 4) DEMO
    // ======================================================================

    public static void main(String[] args) {
        McpServer server = new McpServer("demo");

        server.register(new McpTool(
                "researcher",
                "Gather facts about a topic. Use BEFORE writing.",
                Map.of("type", "object",
                       "properties", Map.of("topic", Map.of("type", "string")),
                       "required", List.of("topic")),
                Skill8MultiAgentMcp::researcherAgent
        ));
        server.register(new McpTool(
                "writer",
                "Turn notes into prose for a given audience.",
                Map.of("type", "object",
                       "properties", Map.of(
                               "notes", Map.of("type", "string"),
                               "audience", Map.of("type", "string")),
                       "required", List.of("notes")),
                Skill8MultiAgentMcp::writerAgent
        ));

        System.out.println("DISCOVERY (what an MCP client sees on connect):");
        for (var t : server.listTools()) {
            System.out.println("  - " + t.get("name") + ": " + t.get("description"));
        }

        Supervisor sup = new Supervisor(server, 5);
        System.out.println("\nSUPERVISOR RUN  goal='MCP':");
        System.out.println("  " + sup.run("MCP"));
        System.out.println("\nSUPERVISOR RUN  goal='A2A':");
        System.out.println("  " + sup.run("A2A"));
    }
}

/* ============================================================================
 * PART C — PITFALLS & ANTI-PATTERNS
 * ============================================================================
 * X Reaching for multi-agent on day one. Most "multi-agent" systems would
 *   be simpler and faster as one agent + more MCP tools.
 * X Sub-agents that return their entire scratchpad to the supervisor.
 * X No step budget on the supervisor — runaway loops.
 * X Bespoke tool protocols when MCP exists — you lose the ecosystem.
 * X Trusting remote MCP server output (treat as untrusted; see Skill 5).
 * X A2A loops without idempotency keys — duplicate task execution.
 *
 * ============================================================================
 * PRODUCTION CHECKLIST
 * ============================================================================
 * [ ] Internal tool surfaces exposed via MCP (Spring AI / LangChain4j).
 * [ ] Tool schemas auto-generated from records (Skill 2).
 * [ ] Supervisor enforces max_steps AND wall-clock timeout per request.
 * [ ] Each sub-agent has its own system prompt, model, and tool set.
 * [ ] Sub-agent results are STRUCTURED (records), one per call.
 * [ ] OpenTelemetry trace IDs propagate across MCP/A2A boundaries.
 * [ ] Remote MCP output flows through the Skill 5 sanitizer.
 * [ ] A2A tasks carry idempotency keys; receivers dedupe.
 * [ ] Cost + latency dashboards split by sub-agent.
 * [ ] Public agents publish an A2A "agent card".
 *
 * ============================================================================
 * FURTHER READING
 * ============================================================================
 * - modelcontextprotocol.io  (spec, Java SDK, server registry)
 * - google.github.io/A2A     (Agent-to-Agent protocol, Java reference)
 * - spring-ai-mcp-server-spring-boot, langchain4j-mcp
 * - Anthropic blog: "Building effective agents"
 * ============================================================================
 */
