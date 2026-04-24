/* ============================================================================
 * SKILL 2 — TOOL & CONTRACT DESIGN (Java)
 * ============================================================================
 *
 * READ skill_2_tool_contracts.py for the full theory. Summary:
 *   - The LLM will send malformed tool args. Catch it at the door with a
 *     strict schema. Return errors AS DATA so the LLM can recover.
 *   - The four contract layers: TYPE, SHAPE, CONSTRAINTS, CROSS-FIELD.
 *   - Errors returned, not thrown. Idempotency keys on writes.
 *
 *
 * PART A — JAVA STACK FOR CONTRACTS
 * ============================================================================
 *
 * THE STANDARD STACK
 * ------------------
 * - `record` for the input DTO (immutable, concise, auto equals/hashCode).
 * - Jakarta Bean Validation 3.0 annotations (@NotBlank, @Size, @Pattern,
 *   @Min, @Max, @Email, @Past, @Future, …).
 * - Hibernate Validator (the reference implementation) runs the annotations.
 * - Compact constructor of the record handles cross-field rules and
 *   normalization.
 * - JSON Schema generation: `victools/jsonschema-generator` with the
 *   JakartaValidationModule emits the schema you send to the LLM provider.
 *
 *
 * MAVEN DEPENDENCIES
 * ------------------
 *   <dependency>
 *     <groupId>org.hibernate.validator</groupId>
 *     <artifactId>hibernate-validator</artifactId>
 *     <version>8.0.x</version>
 *   </dependency>
 *   <dependency>
 *     <groupId>org.glassfish</groupId>
 *     <artifactId>jakarta.el</artifactId>
 *     <version>4.0.2</version>
 *   </dependency>
 *
 *
 * PART B — PRACTICAL APPLICATIONS
 * ============================================================================
 *
 * REAL JAVA AGENT FRAMEWORKS USE THIS PATTERN
 * -------------------------------------------
 * - LangChain4j @Tool annotation introspects parameter types and Bean
 *   Validation annotations to build the JSON Schema for the LLM.
 * - Spring AI's @Tool functions follow the same pattern via
 *   MethodToolCallback.
 * - Quarkus LangChain4j @ToolBox auto-generates schemas from records.
 *
 * Result: write the validated record once, every framework consumes it.
 * Single source of truth.
 *
 *
 * COMMON ENTERPRISE TOOL ARCHETYPES (and the schema gotchas)
 * ---------------------------------------------------------
 * 1. JDBC query tool: input = parameterized SQL parameters (NEVER raw SQL).
 *    Use @Pattern to constrain table names to a whitelist.
 *
 * 2. Kafka publish tool: input = topic, key, payload. Constrain topic with
 *    @Pattern matching your topic naming convention so the LLM can't
 *    accidentally publish to "production.audit-log".
 *
 * 3. JIRA / Confluence integration: include @Pattern for project keys
 *    (`^[A-Z]{2,10}-\d+$`); rejects "the project" before it hits the API.
 *
 * 4. File operation tool: validate path with @Pattern that excludes
 *    "..", absolute paths outside an allowed root, etc. Path traversal
 *    via LLM is a real attack class.
 *
 * 5. Internal microservice call: use @Valid on nested records so the
 *    inner DTO is also validated.
 *
 *
 * EXTRACTING SCHEMAS FOR LLM PROVIDERS
 * ------------------------------------
 *   import com.github.victools.jsonschema.generator.*;
 *   import com.github.victools.jsonschema.module.jakarta.validation.*;
 *
 *   var configBuilder = new SchemaGeneratorConfigBuilder(SchemaVersion.DRAFT_2020_12);
 *   configBuilder.with(new JakartaValidationModule(...));
 *   var schema = new SchemaGenerator(configBuilder.build())
 *                    .generateSchema(BookFlightInput.class);
 *
 * Send `schema` as the `parameters` field of your tool definition to
 * OpenAI / Anthropic / Bedrock.
 * ============================================================================
 */
import jakarta.validation.*;
import jakarta.validation.constraints.*;
import java.util.Set;

public class Skill2ToolContracts {

    // ------------------------------------------------------------------------
    // INPUT SCHEMA — the contract the LLM must satisfy.
    // Each annotation is a runtime check AND a schema hint.
    //   @Size(min=3,max=3) — IATA codes are exactly 3 letters.
    //   @Pattern           — explicit regex; explicit error message.
    //   @Min/@Max          — numeric bounds.
    // ------------------------------------------------------------------------
    public record BookFlightInput(
        @NotBlank @Size(min = 3, max = 3) String origin,
        @NotBlank @Size(min = 3, max = 3) String destination,
        @Pattern(regexp = "\\d{4}-\\d{2}-\\d{2}",
                 message = "must be ISO date YYYY-MM-DD") String date,
        @Pattern(regexp = "economy|business|first") String cabin,
        @Min(1) @Max(9) int passengers,
        // Idempotency key: orchestrator generates (UUID), tool forwards as
        // an HTTP header to the upstream API. Prevents double-bookings on
        // retry (Skill 4).
        String idempotencyKey
    ) {
        // Compact constructor: runs after field assignment. The right place
        // for cross-field rules and normalization. Throws IAE on failure;
        // the tool method below converts to a TOOL_ERROR string.
        public BookFlightInput {
            if (origin != null) origin = origin.toUpperCase();
            if (destination != null) destination = destination.toUpperCase();
            if (origin != null && origin.equals(destination))
                throw new IllegalArgumentException("origin and destination must differ");
        }
    }

    // The Validator is THREAD-SAFE and EXPENSIVE to construct. Build once,
    // reuse forever. In Spring/Quarkus apps, inject the framework's bean.
    private static final Validator VALIDATOR =
            Validation.buildDefaultValidatorFactory().getValidator();

    // ------------------------------------------------------------------------
    // THE TOOL — VALIDATE → EXECUTE → RETURN.
    // We never let exceptions cross the agent boundary; the orchestrator
    // loop would die. Convert to a string the LLM can read on retry.
    // ------------------------------------------------------------------------
    public static String bookFlight(BookFlightInput input) {
        Set<ConstraintViolation<BookFlightInput>> violations = VALIDATOR.validate(input);
        if (!violations.isEmpty()) {
            StringBuilder sb = new StringBuilder("TOOL_ERROR: ");
            for (var v : violations) {
                sb.append(v.getPropertyPath()).append("=").append(v.getInvalidValue())
                  .append(": ").append(v.getMessage()).append("; ");
            }
            return sb.toString();
        }
        // Production: forward `input.idempotencyKey()` as an HTTP header.
        return String.format("Booked %s->%s on %s (%s, %d pax)",
                input.origin(), input.destination(), input.date(),
                input.cabin(), input.passengers());
    }

    public static void main(String[] args) {
        // GOOD: passes all constraints + cross-field check.
        System.out.println(bookFlight(new BookFlightInput(
                "sfo", "jfk", "2026-05-10", "economy", 2, "idem-1")));

        // BAD: date doesn't match the regex. Returns TOOL_ERROR for the
        // LLM to read and retry.
        System.out.println(bookFlight(new BookFlightInput(
                "SFO", "JFK", "next tuesday", "economy", 1, "idem-2")));

        // BAD: same airport. Compact constructor throws IAE; in production,
        // wrap construction in try/catch and convert to TOOL_ERROR too.
        try {
            bookFlight(new BookFlightInput("SFO", "SFO", "2026-05-10",
                                           "economy", 1, "idem-3"));
        } catch (IllegalArgumentException e) {
            System.out.println("TOOL_ERROR: " + e.getMessage());
        }
    }
}
/* ============================================================================
 * PART C — PITFALLS, CHECKLIST (full list in Python file)
 * ============================================================================
 * JAVA-SPECIFIC PITFALLS
 *   ❌  Validator built per-request. → expensive; cache it.
 *   ❌  @Valid forgotten on nested fields. → inner DTOs not validated.
 *   ❌  Throwing from compact constructor without catching at the boundary.
 *         → kills the agent loop.
 *   ❌  Hand-written JSON Schema diverges from the record. → use
 *         victools/jsonschema-generator with Jakarta validation module.
 *
 * CHECKLIST
 *   [ ] Every tool has an input record with Bean Validation annotations.
 *   [ ] Validator is a singleton.
 *   [ ] Tool method catches IAE from compact constructor.
 *   [ ] Validation errors returned as data, never thrown.
 *   [ ] Write tools accept and forward an idempotency key.
 *   [ ] JSON Schema auto-generated from the record.
 *
 * FURTHER READING
 *   - Hibernate Validator reference docs.
 *   - victools/jsonschema-generator README.
 *   - LangChain4j @Tool annotation source — instructive read.
 * ============================================================================ */
