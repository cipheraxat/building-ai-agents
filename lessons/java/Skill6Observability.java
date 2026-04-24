/* ============================================================================
 * SKILL 6 — EVALUATION & OBSERVABILITY (Java)
 * ============================================================================
 *
 * READ skill_6_observability.py for the full theory. Summary:
 *   - Observability = WHAT happened (reactive). Eval = WILL it work (proactive).
 *   - Three pillars: logs, metrics, traces. Traces are most useful for agents.
 *   - Span attributes are the difference between useful and useless traces.
 *   - Three grader types: exact-match, programmatic, LLM-as-judge.
 *   - Eval runs in CI. Regression blocks merge.
 *
 *
 * PART A — JVM OBSERVABILITY STACK
 * ============================================================================
 *
 * THE STANDARD STACK
 * ------------------
 * - OpenTelemetry Java SDK (api + sdk + exporter-otlp). Vendor-neutral.
 * - OpenTelemetry Java Agent: -javaagent attaches at startup, auto-
 *   instruments JDBC, HTTP clients, Kafka, gRPC, etc. with ZERO code
 *   changes. Highly recommended for new projects.
 * - Micrometer: metrics facade (similar to SLF4J but for metrics).
 *   Plays well with OTel; Spring Boot exposes Micrometer by default.
 *
 * BACKENDS
 * --------
 * - Open: Jaeger (traces), Tempo (Grafana stack), Prometheus (metrics).
 * - SaaS: Datadog, Honeycomb, New Relic, Dynatrace, Lightstep.
 * - LLM-specialized: Langfuse, LangSmith, Phoenix, Helicone — emit OTel,
 *   add LLM-specific dashboards (token cost, prompt diffs, eval scores).
 *
 *
 * EVAL FRAMEWORKS (JAVA-FRIENDLY)
 * -------------------------------
 * - JUnit 5: write evals as @Test methods; use @ParameterizedTest with
 *   @CsvSource or @MethodSource for the eval set. Run in CI like any test.
 * - LangChain4j has a small evaluation API (StringEvaluator).
 * - Promptfoo (Node CLI): can be invoked from Maven via exec-maven-plugin
 *   if you want its rich diffing UI.
 * - Custom: roll your own — eval is conceptually a test framework with
 *   non-binary scoring.
 *
 *
 * PART B — PRACTICAL APPLICATIONS
 * ============================================================================
 *
 * SPRING BOOT × OTEL — THE PATTERN
 * --------------------------------
 *   1. Add the otel java agent to your container image.
 *   2. Set OTEL_SERVICE_NAME, OTEL_EXPORTER_OTLP_ENDPOINT env vars.
 *   3. For LLM-specific spans, get the tracer from GlobalOpenTelemetry:
 *      Tracer tracer = GlobalOpenTelemetry.getTracer("agent");
 *      Span span = tracer.spanBuilder("llm.call").startSpan();
 *      try (Scope s = span.makeCurrent()) {
 *          span.setAttribute("llm.model", model);
 *          ...
 *      } finally {
 *          span.end();
 *      }
 *
 * Use try-with-resources on the Scope. Forgetting to close detaches the
 * span from the current thread and child spans land at the wrong parent
 * (a class of bug that's painful to debug).
 *
 *
 * COST TRACKING IN PRODUCTION
 * ---------------------------
 * Maintain a price-per-1k-tokens lookup table per (model, type). Compute
 * llm.cost.usd on every span. Aggregate via Micrometer:
 *   meterRegistry.counter("llm.cost.usd", "model", model).increment(cost);
 * Now you can dashboard cost per model per endpoint per tenant.
 *
 *
 * EVAL IN CI (THE WORKFLOW THAT SCALES)
 * -------------------------------------
 *   - Eval cases live in src/test/resources/evals/*.json.
 *   - Maven `verify` runs the eval suite (skip on `mvn test` for speed).
 *   - GitHub Actions / Jenkins runs `mvn verify`, posts the score as a
 *     PR comment, FAILS the build if score regresses below threshold.
 *
 *
 * THIS FILE
 * ---------
 * In-process Span/Tracer (no external deps) so you can SEE the structure.
 * Shape closely matches OpenTelemetry — port to OTel by replacing the
 * Tracer class.
 * ============================================================================
 */
import java.util.*;

public class Skill6Observability {

    // ------------------------------------------------------------------------
    // MINIMAL OPENTELEMETRY-SHAPED TRACER
    // Span has name, attributes, duration, children. Tracer keeps a stack of
    // currently-open spans; new spans become children of the top of stack.
    // (Real OTel uses ThreadLocal Context for this; same idea.)
    // ------------------------------------------------------------------------
    static class Span implements AutoCloseable {
        String name;
        Map<String, Object> attrs = new LinkedHashMap<>();
        long startNs = System.nanoTime();
        long durationNs;
        List<Span> children = new ArrayList<>();
        Span parent;

        Span(String name, Span parent) { this.name = name; this.parent = parent; }
        void set(String k, Object v) { attrs.put(k, v); }
        @Override public void close() {
            durationNs = System.nanoTime() - startNs;
            Tracer.current = parent;
        }

        void print(String indent) {
            System.out.printf("%s%s (%.1fms) %s%n",
                    indent, name, durationNs / 1_000_000.0, attrs);
            for (Span c : children) c.print(indent + "  ");
        }
    }

    static class Tracer {
        static Span current = null;
        static List<Span> rootSpans = new ArrayList<>();

        static Span start(String name) {
            Span s = new Span(name, current);
            if (current != null) current.children.add(s);
            else rootSpans.add(s);
            current = s;
            return s;
        }
    }

    // ------------------------------------------------------------------------
    // SAMPLE INSTRUMENTED CODE
    // The PATTERN is what to copy: every external call wrapped, every span
    // carries enough attributes to debug WITHOUT reading the source.
    // `llm.*` keys follow OTel GenAI semantic conventions.
    // ------------------------------------------------------------------------
    static String fakeLlm(String prompt) throws InterruptedException {
        Thread.sleep(50);
        return "answer(" + prompt.length() + " chars)";
    }

    static List<String> retrieve(String query) throws InterruptedException {
        try (Span s = Tracer.start("retrieve")) {
            s.set("retrieval.query", query);
            Thread.sleep(20);
            List<String> docs = List.of("doc-0", "doc-1", "doc-2");
            s.set("retrieval.k", docs.size());
            s.set("retrieval.top_doc_ids", docs.toString());
            return docs;
        }
    }

    static String callLlm(String prompt, String model) throws InterruptedException {
        try (Span s = Tracer.start("llm.call")) {
            s.set("llm.model", model);
            s.set("llm.prompt.tokens", prompt.length() / 4);
            String out = fakeLlm(prompt);
            s.set("llm.completion.tokens", out.length() / 4);
            // Cost calc — replace with a real price lookup table.
            double cost = (prompt.length() + out.length()) / 4.0 * 0.000002;
            s.set("llm.cost.usd", String.format("%.6f", cost));
            return out;
        }
    }

    static String agentRun(String question) throws InterruptedException {
        try (Span s = Tracer.start("agent.run")) {
            s.set("user.question", question);
            List<String> docs = retrieve(question);
            String prompt = "Q: " + question + "\nDocs: " + docs;
            String answer = callLlm(prompt, "gpt-x");
            s.set("answer.length", answer.length());
            return answer;
        }
    }

    // ------------------------------------------------------------------------
    // EVAL SET — frozen list + cheap deterministic grader.
    // In production, this is a JUnit @ParameterizedTest reading from a
    // JSON file under src/test/resources/evals/.
    // ------------------------------------------------------------------------
    record EvalCase(String question, String mustContain) {}

    static Map<String, Object> runEval(List<EvalCase> cases) throws InterruptedException {
        int passed = 0;
        for (EvalCase c : cases)
            if (agentRun(c.question()).contains(c.mustContain())) passed++;
        return Map.of(
            "total",  cases.size(),
            "passed", passed,
            "score",  (double) passed / cases.size()
        );
    }

    public static void main(String[] args) throws InterruptedException {
        agentRun("What is our refund policy?");
        System.out.println("--- traces ---");
        for (Span root : Tracer.rootSpans) root.print("");

        Tracer.rootSpans.clear();
        var report = runEval(List.of(
            new EvalCase("What is our refund policy?", "answer"),
            new EvalCase("How long is shipping?",      "answer")
        ));
        System.out.println("\n--- eval ---");
        System.out.println(report);
    }
}
/* ============================================================================
 * PART C — PITFALLS, CHECKLIST (full list in Python file)
 * ============================================================================
 * JAVA-SPECIFIC PITFALLS
 *   ❌  Forgetting `try (Scope s = span.makeCurrent())` → child spans land
 *         at the wrong parent in async code. Always use try-with-resources.
 *   ❌  Synchronous BatchSpanProcessor in tests / serverless cold start.
 *         Use SimpleSpanProcessor for tests; flush before shutdown in
 *         serverless.
 *   ❌  Not using OTel auto-instrumentation. → re-implementing what the
 *         java agent gives you for free.
 *   ❌  Storing Span on the wrong Context in @Async methods. → use
 *         Context.taskWrapping() or io.opentelemetry.context.Context.
 *
 * CHECKLIST (Java additions)
 *   [ ] OpenTelemetry java agent attached at startup.
 *   [ ] Tracer per service (`GlobalOpenTelemetry.getTracer(name)`).
 *   [ ] try-with-resources on Scope objects.
 *   [ ] Cost computed on every llm.* span via a price lookup table.
 *   [ ] Eval suite runs in `mvn verify`; CI fails on regression.
 *   [ ] Trace ID surfaced to user-facing error responses.
 *
 * FURTHER READING
 *   - OpenTelemetry Java docs (https://opentelemetry.io/docs/languages/java).
 *   - OTel GenAI Semantic Conventions.
 *   - LangChain4j observability docs.
 *   - Hamel Husain's blog on LLM evaluation (general but excellent).
 * ============================================================================ */
