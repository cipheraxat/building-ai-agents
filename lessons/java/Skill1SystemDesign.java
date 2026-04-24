/* ============================================================================
 * SKILL 1 — SYSTEM DESIGN FOR AI AGENTS (Java)
 * ============================================================================
 *
 * READ skill_1_system_design.py first for the full theory section. This file
 * is the Java translation, with notes on JVM-specific stack choices.
 *
 *
 * PART A — THEORY (CONDENSED)
 * ============================================================================
 *
 * The four-part mental model of every production agent:
 *
 *   ┌──────────────────────────────────────────────────────────────┐
 *   │  PLANNER     — the LLM. Decides "what should happen next?"   │
 *   │  TOOLS       — pure functions. Do work in the real world.    │
 *   │  MEMORY      — external storage. Survives across runs.       │
 *   │  ORCHESTRATOR — your code. Routes, enforces budgets, logs.   │
 *   └──────────────────────────────────────────────────────────────┘
 *
 * Two non-negotiable safety rails on the loop:
 *   - STEP BUDGET    — cap iterations. Stops runaway loops.
 *   - WALL TIMEOUT   — cap total time. Same idea, different axis.
 *
 *
 * PART B — JVM-SPECIFIC PRACTICAL APPLICATIONS
 * ============================================================================
 *
 * STACK CHOICES YOU'LL FACE
 * -------------------------
 * - LangChain4j: the de-facto LLM framework on the JVM. Provides
 *   ChatLanguageModel, Tool annotations, AiServices for declarative agents.
 * - Spring AI: tighter integration if you're already on Spring Boot;
 *   ChatClient + Advisor pattern, similar conceptually.
 * - Quarkus LangChain4j extension: native-image friendly; great for serverless.
 * - Bare API SDKs (OpenAI Java SDK, Anthropic Java SDK): use when you want
 *   minimum dependencies and full control.
 *
 * WHY JAVA SHINES FOR PRODUCTION AGENTS
 * -------------------------------------
 * - Strong typing catches schema drift at compile time (records + sealed).
 * - Mature observability ecosystem (OpenTelemetry, Micrometer).
 * - Threading primitives (virtual threads in JDK 21+) make parallel tool
 *   calls cheap.
 * - Existing enterprise integrations: same JDBC, Kafka, gRPC clients you
 *   already use become "tools" with no new infra.
 *
 * TYPICAL JAVA AGENT DEPLOYMENT
 * -----------------------------
 * - Containerized Spring Boot service behind a load balancer.
 * - Memory: Redis (short-term) + pgvector / Qdrant (long-term).
 * - Tool invocations: existing REST clients with Resilience4j wrappers.
 * - Observability: OpenTelemetry → OTLP → Honeycomb / Datadog / Tempo.
 * - Eval: JUnit + a custom Eval suite that runs in CI.
 *
 *
 * Compile/Run (no external deps):
 *   javac Skill1SystemDesign.java && java Skill1SystemDesign
 * ============================================================================
 */
import java.util.*;
import java.util.function.Function;

public class Skill1SystemDesign {

    // ------------------------------------------------------------------------
    // MEMORY — encapsulate the storage choice. Tomorrow you swap to Redis;
    // the orchestrator code does not change a line.
    // ------------------------------------------------------------------------
    static class Memory {
        // LinkedHashMap preserves insertion order, useful when composing the
        // final reply from accumulated step results.
        private final Map<String, Object> store = new LinkedHashMap<>();

        public Object get(String k)             { return store.get(k); }
        public void put(String k, Object v)     { store.put(k, v); }
        public Collection<Object> values()      { return store.values(); }
    }

    // ------------------------------------------------------------------------
    // TOOL — name + description (LLM reads it) + the function itself.
    // Common signature lets the orchestrator dispatch generically. Skill 2
    // shows how to validate args before invoking .fn().
    // ------------------------------------------------------------------------
    record Tool(String name, String description,
                Function<Map<String, Object>, Object> fn) {}

    // ------------------------------------------------------------------------
    // ACTION — discriminated union. In a larger codebase, prefer:
    //   sealed interface Action permits ToolCall, Subagent, Final {}
    // Sealed types let the compiler enforce exhaustive switch.
    // ------------------------------------------------------------------------
    record Action(String kind, String name, Map<String, Object> args) {}

    // ------------------------------------------------------------------------
    // PLANNER — stand-in for the LLM. In production this function:
    //   1. Builds prompt: system + tool schemas + memory snapshot + user msg.
    //   2. Calls the LLM (e.g. via LangChain4j ChatLanguageModel.generate).
    //   3. Parses the response (Jackson) into an Action.
    // The orchestrator code does not change when you wire in a real LLM.
    // ------------------------------------------------------------------------
    static List<Action> planner(String userInput, Memory memory) {
        if (userInput.contains("weather")) {
            return List.of(
                new Action("tool", "get_weather", Map.of("city", "Paris")),
                new Action("subagent", "summarizer", Map.of()),
                new Action("final", "", Map.of())
            );
        }
        return List.of(
            new Action("tool", "add_numbers", Map.of("a", 2, "b", 3)),
            new Action("final", "", Map.of())
        );
    }

    // ------------------------------------------------------------------------
    // SUB-AGENT — context isolation in action. Receives ONLY what it needs;
    // returns ONE string; never returns its scratchpad.
    // ------------------------------------------------------------------------
    static String summarizerSubagent(String text) {
        return "SUMMARY(" + text.length() + " chars): "
                + text.substring(0, Math.min(40, text.length())) + "...";
    }

    // ------------------------------------------------------------------------
    // ORCHESTRATOR — the brain stem. Doesn't decide WHAT to do (planner's
    // job); just ROUTES. The two lines that prevent 80% of incidents:
    //   - if (step >= maxSteps): step budget
    //   - memory.put(...): persisted intermediate results enable resume + debug
    // ------------------------------------------------------------------------
    static class Orchestrator {
        private final Map<String, Tool> tools = new HashMap<>();
        private final int maxSteps;
        private final Memory memory = new Memory();

        Orchestrator(List<Tool> ts, int maxSteps) {
            ts.forEach(t -> tools.put(t.name(), t));
            this.maxSteps = maxSteps;
        }

        String run(String userInput) {
            List<Action> plan = planner(userInput, memory);

            for (int step = 0; step < plan.size(); step++) {
                // SAFETY RAIL: step budget. The single line that prevents
                // a confused agent from burning $1000 of credit overnight.
                if (step >= maxSteps) return "ERROR: step budget exceeded";

                Action a = plan.get(step);
                switch (a.kind()) {
                    case "tool" -> {
                        // Production: validate a.args against a Hibernate
                        // Validator schema HERE (Skill 2).
                        Object result = tools.get(a.name()).fn().apply(a.args());
                        memory.put("step_" + step, result);
                    }
                    case "subagent" -> {
                        Object last = memory.get("step_" + (step - 1));
                        memory.put("step_" + step,
                                summarizerSubagent(String.valueOf(last)));
                    }
                    case "final" -> {
                        // Compose the user-facing reply in code from memory.
                        // Cheaper, deterministic, unit-testable.
                        StringJoiner sj = new StringJoiner(" | ");
                        memory.values().forEach(v -> sj.add(String.valueOf(v)));
                        return sj.toString();
                    }
                }
            }
            return "no final action returned";
        }
    }

    public static void main(String[] args) {
        Tool weather = new Tool("get_weather", "Get weather for a city.",
                a -> a.get("city") + ": 22°C, sunny");
        Tool add = new Tool("add_numbers", "Add two integers.",
                a -> ((int) a.get("a")) + ((int) a.get("b")));

        Orchestrator agent = new Orchestrator(List.of(weather, add), 5);
        System.out.println("Q1: " + agent.run("what's the weather?"));
        System.out.println("Q2: " + agent.run("add stuff"));
    }
}
/* ============================================================================
 * PART C — PITFALLS & PRODUCTION CHECKLIST (see Python file for full list)
 * ============================================================================
 * KEY JAVA-SPECIFIC PITFALLS:
 *   ❌  Blocking the event loop with sync HTTP calls in a Reactive stack.
 *         Use WebClient / async LangChain4j models when on Project Reactor.
 *   ❌  Storing memory in a singleton bean without thread-safety.
 *         Use ConcurrentHashMap or a dedicated session-scoped bean.
 *   ❌  Ignoring virtual threads (JDK 21+). For tool fan-out, virtual
 *         threads are dramatically simpler than CompletableFuture chains.
 *
 * PRODUCTION CHECKLIST (Java-specific additions):
 *   [ ] Step + timeout budgets enforced.
 *   [ ] Tools registered as Spring/CDI beans for testability.
 *   [ ] Memory backed by a Redis/Postgres-backed implementation in prod.
 *   [ ] Use sealed interfaces for Action types in larger codebases.
 *   [ ] OpenTelemetry auto-instrumentation enabled (-javaagent).
 *
 * FURTHER READING
 *   - LangChain4j docs (https://docs.langchain4j.dev).
 *   - Spring AI reference docs.
 *   - "Effective Java" item on sealed types and exhaustive switch.
 * ============================================================================ */
