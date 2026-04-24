/* ============================================================================
 * SKILL 3 — RETRIEVAL ENGINEERING (Java)
 * ============================================================================
 *
 * READ skill_3_retrieval.py for the full theory. Summary:
 *   - Pipeline: chunk → embed → store → search → re-rank → prompt.
 *   - "Lost in the middle": fewer, better chunks beat more chunks.
 *   - Hybrid (vector + BM25) for keyword-heavy domains.
 *   - Recall@k as the retrieval-quality metric.
 *
 *
 * PART A — JAVA RAG STACK
 * ============================================================================
 *
 * EMBEDDING MODELS (java)
 * -----------------------
 * - LangChain4j EmbeddingModel: unified API; impls for OpenAI, Cohere,
 *   Vertex, Bedrock, HuggingFace, Ollama (local), Mistral.
 * - Spring AI EmbeddingClient: similar abstraction for Spring users.
 * - DJL (Deep Java Library): run sentence-transformers / BGE locally on
 *   ONNX or PyTorch. Useful for air-gapped deployments.
 *
 *
 * VECTOR STORES (jvm-friendly)
 * ----------------------------
 * - pgvector (Postgres extension): start here if you already use Postgres.
 *   Supports IVFFlat and HNSW indexes; queryable from regular JDBC.
 * - Qdrant: REST + gRPC; great Java client; strong filter support.
 * - Weaviate: Java client; built-in hybrid search.
 * - Elasticsearch / OpenSearch: knn_vector field type; combines well with
 *   BM25 via existing query DSL.
 * - Milvus, Pinecone (managed), Vespa: all have Java clients.
 *
 *
 * RE-RANKERS (jvm)
 * ----------------
 * - Cohere Rerank API (HTTP, easy).
 * - BGE-reranker / Voyage rerank via DJL (local).
 *
 *
 * PART B — PRACTICAL APPLICATIONS
 * ============================================================================
 *
 * REAL ARCHITECTURES
 * ------------------
 * - Confluence/Jira RAG (enterprise search): index every page, chunk by
 *   heading, embed with OpenAI text-embedding-3-small, store in pgvector,
 *   filter by space-permission ACLs at query time.
 *
 * - Source code RAG (Copilot-style): chunk by function/class, embed with
 *   a code-specialized model (e.g. CodeBERT, Voyage code-2), heavy
 *   re-ranking (cross-encoder) because file paths/identifiers matter.
 *
 * - Compliance RAG (regulated industries): every chunk tagged with
 *   document version + jurisdiction + effective date; queries filter
 *   on these so the model can't cite outdated regs.
 *
 *
 * MULTI-TENANCY (THE THING TEAMS FORGET)
 * --------------------------------------
 * Two patterns, same as in the Python file:
 *   1. Per-tenant collection in your vector store.
 *   2. Single collection with tenant_id metadata, every query filtered.
 * In Spring, use a method-security expression on the retrieval service:
 *   @PreAuthorize("#tenantId == authentication.tenantId")
 * to enforce at the boundary.
 *
 *
 * Compile/Run (no external deps):
 *   javac Skill3Retrieval.java && java Skill3Retrieval
 * ============================================================================
 */
import java.util.*;
import java.util.regex.*;

public class Skill3Retrieval {

    // ------------------------------------------------------------------------
    // 1) CHUNKING — overlap so we never split a sentence cleanly in two.
    // The single highest-impact RAG knob; tune size + overlap before
    // anything else.
    // ------------------------------------------------------------------------
    static List<String> chunk(String text, int size, int overlap) {
        String[] words = text.split("\\s+");
        List<String> out = new ArrayList<>();
        for (int i = 0; i < words.length; i += (size - overlap)) {
            int end = Math.min(i + size, words.length);
            out.add(String.join(" ", Arrays.copyOfRange(words, i, end)));
            if (end == words.length) break;
        }
        return out;
    }

    // ------------------------------------------------------------------------
    // 2) EMBED — toy bag-of-words. Same INTERFACE as a real embedder
    // (text → vector); only the implementation differs. Swap with
    // LangChain4j's EmbeddingModel.embed(text) and the rest is unchanged.
    // ------------------------------------------------------------------------
    static final Pattern TOKEN = Pattern.compile("[a-z]+");

    static Map<String, Integer> embed(String text) {
        Map<String, Integer> v = new HashMap<>();
        Matcher m = TOKEN.matcher(text.toLowerCase());
        while (m.find()) v.merge(m.group(), 1, Integer::sum);
        return v;
    }

    // Cosine similarity: magnitude-independent, range -1..1.
    static double cosine(Map<String, Integer> a, Map<String, Integer> b) {
        Set<String> keys = new HashSet<>(a.keySet());
        keys.addAll(b.keySet());
        double dot = 0, na = 0, nb = 0;
        for (String k : keys) {
            int x = a.getOrDefault(k, 0), y = b.getOrDefault(k, 0);
            dot += x * y;  na += x * x;  nb += y * y;
        }
        return (na == 0 || nb == 0) ? 0 : dot / (Math.sqrt(na) * Math.sqrt(nb));
    }

    // ------------------------------------------------------------------------
    // 3) VECTOR STORE — linear scan. Fine up to a few thousand chunks; a
    // real DB uses HNSW/IVF for millions. Conceptually same API though.
    // ------------------------------------------------------------------------
    record Doc(String id, String text, Map<String, Integer> vec) {}

    static class VectorStore {
        final List<Doc> docs = new ArrayList<>();

        void add(String id, String text) {
            int i = 0;
            for (String c : chunk(text, 40, 10))
                docs.add(new Doc(id + "#" + (i++), c, embed(c)));
        }

        List<Map.Entry<Double, Doc>> search(String query, int k) {
            Map<String, Integer> q = embed(query);
            List<Map.Entry<Double, Doc>> scored = new ArrayList<>();
            for (Doc d : docs) scored.add(Map.entry(cosine(q, d.vec()), d));
            scored.sort((x, y) -> Double.compare(y.getKey(), x.getKey()));
            return scored.subList(0, Math.min(k, scored.size()));
        }
    }

    // ------------------------------------------------------------------------
    // 4) RE-RANK — cheap second-stage scoring on top-K. Real implementations
    // use a cross-encoder; here we blend similarity + query-term coverage
    // to demonstrate the technique without a model dependency.
    // ------------------------------------------------------------------------
    static List<Doc> rerank(String query, List<Map.Entry<Double, Doc>> cands) {
        Set<String> qTerms = new HashSet<>();
        Matcher m = TOKEN.matcher(query.toLowerCase());
        while (m.find()) qTerms.add(m.group());

        List<Map.Entry<Double, Doc>> copy = new ArrayList<>(cands);
        copy.sort((a, b) -> Double.compare(score(b, qTerms), score(a, qTerms)));
        return copy.stream().map(Map.Entry::getValue).toList();
    }

    static double score(Map.Entry<Double, Doc> e, Set<String> qTerms) {
        Set<String> dTerms = new HashSet<>();
        Matcher m = TOKEN.matcher(e.getValue().text().toLowerCase());
        while (m.find()) dTerms.add(m.group());
        Set<String> overlap = new HashSet<>(qTerms);
        overlap.retainAll(dTerms);
        double coverage = qTerms.isEmpty() ? 0 : (double) overlap.size() / qTerms.size();
        return 0.4 * e.getKey() + 0.6 * coverage;
    }

    // ------------------------------------------------------------------------
    // 5) PROMPT — top-3 only. With cite-able ids. With "answer only from
    // context" instruction. These three details slash hallucination.
    // ------------------------------------------------------------------------
    static String buildPrompt(String query, List<Doc> docs) {
        StringBuilder ctx = new StringBuilder();
        for (int i = 0; i < Math.min(3, docs.size()); i++)
            ctx.append("[").append(docs.get(i).id()).append("] ")
               .append(docs.get(i).text()).append("\n");
        return "Answer using ONLY the context. Cite source ids in [brackets].\n"
             + "If the context does not contain the answer, say so.\n\n"
             + "CONTEXT:\n" + ctx + "\nQ: " + query;
    }

    public static void main(String[] args) {
        VectorStore s = new VectorStore();
        s.add("policy", "Refunds are issued within 14 days of purchase. " +
                "Items must be unused. Shipping fees are non-refundable. " +
                "Digital goods cannot be refunded once downloaded.");
        s.add("shipping", "Standard shipping takes 3-5 business days. " +
                "Express shipping takes 1-2 business days. " +
                "International orders ship in 7-14 business days.");

        String q = "Can I get a refund on shipping fees?";
        var raw = s.search(q, 5);
        var reranked = rerank(q, raw);
        System.out.println(buildPrompt(q, reranked));
    }
}
/* ============================================================================
 * PART C — PITFALLS, CHECKLIST (see Python file for full version)
 * ============================================================================
 * JAVA-SPECIFIC PITFALLS
 *   ❌  Loading a sentence-transformer model per request via DJL. → cache
 *         the loaded model as a singleton bean; cold load is multi-second.
 *   ❌  Using Spring Data JPA for a hot vector-search path. → bypass; use
 *         JdbcTemplate or the native client. JPA overhead is significant.
 *   ❌  Forgetting to set HNSW parameters on the pgvector index. → defaults
 *         are conservative; tune `m` and `ef_construction` for your scale.
 *
 * CHECKLIST (Java additions)
 *   [ ] Embedding model is a singleton, not per-request.
 *   [ ] Tenant filter applied at the SQL/query level, enforced by
 *       method security on the service.
 *   [ ] Vector index parameters reviewed for your corpus size.
 *   [ ] Re-embedding job is a scheduled batch (Spring Batch / Quartz).
 *
 * FURTHER READING
 *   - LangChain4j RAG docs (https://docs.langchain4j.dev/tutorials/rag).
 *   - pgvector README — index tuning section.
 *   - Spring AI Vector Store reference docs.
 * ============================================================================ */
