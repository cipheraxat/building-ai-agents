/* ============================================================================
 * SKILL 14 — MULTIMODAL & VOICE AGENTS (Java)
 * ============================================================================
 *
 * READ skill_14_multimodal_voice.py for full theory.
 *
 *
 * PART A — THEORY (CONDENSED)
 * ============================================================================
 * Voice/vision agents introduce concurrency and streaming concerns text
 * agents don't have:
 *   1. End-of-turn detection (VAD).
 *   2. Interruptibility (cancel TTS + LLM stream on barge-in).
 *   3. Streaming LLM → streaming TTS at PHRASE granularity.
 *   4. Modality-specific safety (NSFW, voice clone).
 *   5. Cross-modal grounding (cite image regions, not just labels).
 *
 * Voice round-trip target for "feels conversational": <800 ms p95.
 *
 *
 * PART B — JVM-SPECIFIC PRACTICAL APPLICATIONS
 * ============================================================================
 * Stack (Apr 2026):
 *   - Realtime APIs:  OpenAI Realtime, Gemini Live (call from Java via
 *     official HTTP/WebSocket SDKs).
 *   - Orchestration:  LiveKit Agents Java SDK; Pipecat (call out via REST).
 *   - STT:            Deepgram Nova Java client, AssemblyAI Java SDK,
 *                     Whisper via Hugging Face Inference.
 *   - TTS:            ElevenLabs Java SDK, Cartesia (low-latency) WebSocket.
 *   - VAD:            Silero VAD via ONNX Runtime Java.
 *   - Vision:         OpenAI / Anthropic / Google Vertex Java SDKs; for
 *                     documents: Apache Tika, Reducto, Unstructured.
 *
 * Java strengths:
 *   - Virtual threads make a thread-per-call orchestrator simple.
 *   - CompletableFuture + structured concurrency (JDK 21+) for cancel-on-barge.
 *   - Spring WebFlux SSE for browser-side streaming UI.
 *
 *
 * CODE WALKTHROUGH BELOW
 * ============================================================================
 * Stdlib only — we model ORCHESTRATION:
 *   1) VAD             — silence-based end-of-turn detection.
 *   2) streamingLlm()  — yields phrase chunks (Iterator<String>).
 *   3) TTSStream       — consumes phrases; cancellable via volatile flag.
 *   4) VoiceAgent      — wires them with barge-in handling.
 *   5) VisionAgent     — image → grounded answer with region citation.
 * ============================================================================
 */

import java.util.*;
import java.util.concurrent.atomic.AtomicBoolean;

public class Skill14MultimodalVoice {

    // ======================================================================
    // 1) VAD
    // ======================================================================

    public static class VAD {
        public final int silenceMs;
        public final int minVoiceMs;
        private long lastVoiceTs = 0;
        private double voiceRunMs = 0;

        public VAD(int silenceMs, int minVoiceMs) {
            this.silenceMs = silenceMs; this.minVoiceMs = minVoiceMs;
        }

        public String feed(boolean isVoice, int frameMs) {
            if (isVoice) {
                voiceRunMs += frameMs;
                lastVoiceTs = System.currentTimeMillis();
                return voiceRunMs >= minVoiceMs ? "speaking" : "silence";
            }
            if (voiceRunMs == 0) return "silence";
            long elapsed = System.currentTimeMillis() - lastVoiceTs;
            if (elapsed >= silenceMs) {
                voiceRunMs = 0;
                return "end_of_turn";
            }
            return "speaking";
        }
    }

    // ======================================================================
    // 2) STREAMING LLM — yields phrase chunks (.,!?:;)
    // ======================================================================

    private static final Set<Character> PHRASE_BOUNDARIES =
            Set.of('.', ',', '!', '?', ':', ';', '\n');

    public static Iterator<String> streamingLlm(String prompt) {
        String text = "Sure. Here is my answer to: " + prompt
                + ". I hope this helps. Anything else?";
        List<String> phrases = new ArrayList<>();
        StringBuilder buf = new StringBuilder();
        for (char ch : text.toCharArray()) {
            buf.append(ch);
            if (PHRASE_BOUNDARIES.contains(ch)) {
                phrases.add(buf.toString().trim()); buf.setLength(0);
            }
        }
        if (buf.length() > 0) phrases.add(buf.toString().trim());
        return phrases.iterator();
    }

    // ======================================================================
    // 3) TTS STREAM — cancellable via AtomicBoolean. Real impl: close socket.
    // ======================================================================

    public static class TTSStream {
        public final AtomicBoolean cancelled = new AtomicBoolean(false);
        public final List<String> spoken = new ArrayList<>();

        public void speak(Iterator<String> phrases) {
            while (phrases.hasNext()) {
                if (cancelled.get()) { spoken.add("<INTERRUPTED>"); return; }
                spoken.add(phrases.next());
                try { Thread.sleep(50); } catch (InterruptedException e) {
                    Thread.currentThread().interrupt(); return;
                }
            }
        }

        public void cancel() { cancelled.set(true); }
    }

    // ======================================================================
    // 4) VOICE AGENT — orchestrator with barge-in handling.
    // ======================================================================

    public static class VoiceAgent {
        public List<String> converse(String userUtterance,
                                     Integer interruptAfterPhrases) throws InterruptedException {
            TTSStream tts = new TTSStream();
            // Real impl uses Thread.ofVirtual().start(...) on JDK 21+.
            Thread t = new Thread(() -> tts.speak(streamingLlm(userUtterance)));
            t.start();

            if (interruptAfterPhrases != null) {
                while (tts.spoken.size() < interruptAfterPhrases && t.isAlive()) {
                    Thread.sleep(20);
                }
                tts.cancel();
            }
            t.join(2000);
            return tts.spoken;
        }
    }

    // ======================================================================
    // 5) VISION AGENT
    // ======================================================================

    public record Region(String label, int x, int y, int w, int h, double confidence) {}

    public record GroundedAnswer(String answer, List<Region> citations) {}

    static List<Region> detectRegionsFake(byte[] imageBytes) {
        return List.of(
                new Region("cat",   10, 20, 100, 120, 0.94),
                new Region("couch",  0,  0, 300, 200, 0.81)
        );
    }

    public static GroundedAnswer visionAnswer(byte[] image, String question) {
        List<Region> regions = detectRegionsFake(image);
        if (regions.isEmpty())
            return new GroundedAnswer("I cannot see anything to answer that.", List.of());
        Region primary = regions.stream()
                .max(Comparator.comparingDouble(Region::confidence)).orElseThrow();
        return new GroundedAnswer("There is a " + primary.label() + " in the image.",
                List.of(primary));
    }

    // ======================================================================
    // 6) DEMO
    // ======================================================================

    public static void main(String[] args) throws InterruptedException {
        System.out.println("=== VOICE: full response (no interrupt) ===");
        VoiceAgent va = new VoiceAgent();
        for (String p : va.converse("What's the weather in Bengaluru?", null))
            System.out.println("  > " + p);

        System.out.println("\n=== VOICE: user barges in after 2 phrases ===");
        for (String p : va.converse("Tell me a long story about agents.", 2))
            System.out.println("  > " + p);

        System.out.println("\n=== VISION: grounded answer with citation ===");
        GroundedAnswer ans = visionAnswer("<fake-jpeg-bytes>".getBytes(), "What's in the image?");
        System.out.println("  answer:   " + ans.answer());
        for (Region c : ans.citations())
            System.out.printf("  citation: %s bbox=(%d,%d,%d,%d) conf=%.2f%n",
                    c.label(), c.x(), c.y(), c.w(), c.h(), c.confidence());
    }
}

/* ============================================================================
 * PART C — PITFALLS & ANTI-PATTERNS
 * ============================================================================
 * X Hand-stitching STT → LLM → TTS on day one. Use a realtime API.
 * X TTS fed sub-word tokens — sounds robotic.
 * X No barge-in handling.
 * X Sending full-resolution images — cost scales with pixels.
 * X Vision answers without grounding (region citations).
 * X Skipping Skill 13 guards on OCR'd text and STT transcripts.
 * X Voice cloning vulnerability ignored.
 *
 * ============================================================================
 * PRODUCTION CHECKLIST
 * ============================================================================
 * [ ] Realtime API for voice on day one.
 * [ ] VAD-driven end-of-turn with measured silence threshold.
 * [ ] Barge-in cancels both in-flight TTS and the LLM stream.
 * [ ] TTS fed at PHRASE granularity.
 * [ ] Voice round-trip p95 budget defined and tracked (target <800 ms).
 * [ ] Images downscaled to model's documented max effective resolution.
 * [ ] Document layout parsed BEFORE LLM (Tika / Reducto).
 * [ ] Skill 13 guards on OCR'd text and STT transcripts.
 * [ ] Vision answers include region citations or refuse.
 * [ ] NSFW / voice-clone classifiers wired for relevant endpoints.
 * [ ] Multimodal endpoints classified per Skill 12 (often LIMITED or HIGH).
 * ============================================================================
 */
