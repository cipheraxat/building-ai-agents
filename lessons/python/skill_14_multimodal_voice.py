"""
================================================================================
SKILL 14 — MULTIMODAL & VOICE AGENTS
================================================================================

ONE-LINE DEFINITION
-------------------
Multimodal agents accept and emit more than text — images, audio, video,
documents — which forces NEW infrastructure choices around streaming,
turn-taking, modality-specific safety, and latency budgets that text agents
never had to think about.


PART A — THEORY
================================================================================

WHY THIS DESERVES ITS OWN SKILL
-------------------------------
Text agents are sequential: receive prompt → think → respond. Voice and
vision agents are CONCURRENT and STREAMING:

  microphone ⇄ STT ⇄ LLM ⇄ TTS ⇄ speaker     (voice)
       ↑                              ↓
       └────── interrupt detection ───┘

If any leg blocks for >300 ms, the agent feels broken. The architecture
mistakes are different from text agents and you cannot retro-fit them.


THE FIVE NEW PROBLEMS
---------------------
1. END-OF-TURN DETECTION (voice). When did the user stop talking? VAD
   (voice activity detection) + a silence threshold. Too short → cuts off
   user; too long → agent feels slow.
2. INTERRUPTIBILITY. User talks while agent is talking. You MUST cancel
   in-flight TTS, possibly the LLM call too, and re-plan.
3. STREAMING LLM → STREAMING TTS. Text streams in tokens; TTS needs phrase
   boundaries. Buffer to commas/periods, not raw tokens.
4. MODALITY-SPECIFIC SAFETY. Image classifiers for NSFW; voice cloning
   detection; OCR on uploaded docs to apply text guards (Skill 13).
5. CROSS-MODAL GROUNDING. "What's in this image?" must cite image regions,
   not just say "a cat" with no provenance.


THE LATENCY BUDGET (VOICE)
--------------------------
Industry target for "feels conversational" total round-trip:  <800 ms.
Typical breakdown:

    mic → STT first partial   ~150 ms
    STT final → LLM call sent  ~50 ms
    LLM TTFT (cached prompt)  ~250 ms
    first phrase → TTS first audio ~150 ms
    network round-trips         ~100 ms
                              ─────────
    TOTAL                      ~700 ms

Realtime APIs (OpenAI Realtime, Gemini Live, Anthropic streaming) collapse
several legs into one bidirectional stream — usually the right answer in 2026.


PART B — PRACTICAL APPLICATIONS
================================================================================

REAL PRODUCTS
-------------
- CHATGPT VOICE / GEMINI LIVE / CLAUDE VOICE: integrated STT+LLM+TTS over
  one realtime stream. Sub-800 ms end-to-end.
- MEDICAL SCRIBES (Abridge, Nuance DAX, Suki): long-form ambient transcription
  → structured note. Different problem: latency tolerant, accuracy critical.
- WAREHOUSE ROBOTICS / DRIVING ASSISTANTS: vision + LLM for "describe scene
  → propose action". Safety-critical; HIGH risk tier (Skill 12).
- DOCUMENT UNDERSTANDING (Anthropic Files API, OpenAI File Search): PDFs
  with mixed text+tables+images go through a layout parser before the LLM.

VENDOR LANDSCAPE (Apr 2026)
---------------------------
- STT:        Whisper-large-v3, Deepgram Nova, AssemblyAI, Google Chirp.
- TTS:        ElevenLabs, OpenAI TTS, Cartesia (low-latency), Google WaveNet.
- VAD:        Silero VAD, WebRTC VAD.
- Realtime:   OpenAI Realtime API, Google Gemini Live, Pipecat (open-source
              orchestrator), LiveKit Agents, Vapi.
- Vision:     GPT-4o, Claude 3.5 Sonnet, Gemini 2.5; document layout via
              Anthropic Files / Unstructured / Reducto.
- Safety:     NSFW image classifiers (Hugging Face), voice-clone detectors
              (Resemble Detect, Pindrop).

WHAT TO BUILD FIRST
-------------------
1. Pick an integrated REALTIME API for voice. Don't hand-stitch STT+LLM+TTS
   on day one — the orchestration is the hard part.
2. Implement INTERRUPTION HANDLING: barge-in cancels TTS + the LLM stream.
3. For vision: send a downscaled image (1024 px max) — cost scales with
   pixels.
4. For documents: parse layout BEFORE giving to the LLM (tables especially).
5. Apply Skill 13 guards on EXTRACTED text from any modality (OCR'd image,
   transcribed audio).


CODE WALKTHROUGH BELOW
----------------------
Stdlib only — no real audio/vision SDKs. We model the ORCHESTRATION:
  1) `VAD` — silence-based end-of-turn detection.
  2) `StreamingLLM` — generator that yields phrase chunks for TTS.
  3) `TTSStream` — consumes phrase chunks; cancellable on barge-in.
  4) `VoiceAgent` — wires VAD → LLM → TTS with interruption handling.
  5) `VisionAgent` — image bytes → grounded answer with region citation.
"""

from __future__ import annotations
import time, threading
from dataclasses import dataclass, field
from typing import Iterator


# ============================================================================
# 1) VAD — voice activity detection. Triggers end-of-turn after silence_ms
#    of quiet. Real systems use Silero VAD on PCM frames; we simulate.
# ============================================================================

@dataclass
class VAD:
    silence_ms: int = 500              # end of turn after this much silence
    min_voice_ms: int = 200            # ignore stray clicks shorter than this
    _last_voice_ts: float = 0.0
    _voice_run_ms: float = 0.0

    def feed(self, is_voice: bool, frame_ms: int = 20) -> str:
        """Returns 'speaking', 'silence', or 'end_of_turn'."""
        if is_voice:
            self._voice_run_ms += frame_ms
            self._last_voice_ts = time.time()
            return "speaking" if self._voice_run_ms >= self.min_voice_ms else "silence"
        if self._voice_run_ms == 0:
            return "silence"
        elapsed_ms = (time.time() - self._last_voice_ts) * 1000
        if elapsed_ms >= self.silence_ms:
            self._voice_run_ms = 0
            return "end_of_turn"
        return "speaking"


# ============================================================================
# 2) STREAMING LLM — yields PHRASE chunks (not raw tokens) so TTS can speak
#    naturally. Buffers to phrase boundaries (.,!?:;).
# ============================================================================

PHRASE_BOUNDARIES = set(".,!?:;\n")

def streaming_llm(prompt: str) -> Iterator[str]:
    """Pretend an LLM is streaming. Real impl: OpenAI/Anthropic stream API."""
    text = f"Sure. Here is my answer to: {prompt}. I hope this helps. Anything else?"
    buf = ""
    for ch in text:
        buf += ch
        if ch in PHRASE_BOUNDARIES:
            yield buf.strip()
            buf = ""
            time.sleep(0.02)        # mimic per-token latency
    if buf.strip():
        yield buf.strip()


# ============================================================================
# 3) TTS STREAM — consumes phrase chunks; CANCELLABLE on barge-in.
#    Real impl: ElevenLabs / Cartesia websocket; cancel by closing the socket.
# ============================================================================

@dataclass
class TTSStream:
    cancelled: threading.Event = field(default_factory=threading.Event)
    spoken: list[str] = field(default_factory=list)

    def speak(self, phrases: Iterator[str]) -> None:
        for phrase in phrases:
            if self.cancelled.is_set():
                self.spoken.append("<INTERRUPTED>")
                return
            self.spoken.append(phrase)
            time.sleep(0.05)        # mimic synth + playback latency

    def cancel(self) -> None:
        self.cancelled.set()


# ============================================================================
# 4) VOICE AGENT — the orchestrator. Detects user speech mid-response and
#    cancels the in-flight TTS (the most-bungled feature in voice agents).
# ============================================================================

@dataclass
class VoiceAgent:
    vad: VAD = field(default_factory=VAD)

    def converse(self, user_utterance: str,
                 user_interrupts_after_phrases: int | None = None) -> list[str]:
        # Step 1: simulate user has finished speaking → end_of_turn detected.
        # Step 2: kick off LLM stream and TTS in a background thread.
        tts = TTSStream()

        def play():
            tts.speak(streaming_llm(user_utterance))

        t = threading.Thread(target=play)
        t.start()

        # Step 3: simulate barge-in. If the user starts talking after N phrases
        # have been spoken, cancel the TTS (and a real impl would also cancel
        # the LLM stream).
        if user_interrupts_after_phrases is not None:
            while len(tts.spoken) < user_interrupts_after_phrases and t.is_alive():
                time.sleep(0.02)
            tts.cancel()

        t.join(timeout=2.0)
        return tts.spoken


# ============================================================================
# 5) VISION AGENT — image bytes → grounded answer. Citation = bounding box.
#    Stand-in classifier; real impl uses GPT-4o / Claude with detail params.
# ============================================================================

@dataclass
class Region:
    label: str
    bbox: tuple[int, int, int, int]    # (x, y, w, h)
    confidence: float

@dataclass
class GroundedAnswer:
    answer: str
    citations: list[Region]            # MUST be non-empty for grounded claims

def detect_regions_fake(image_bytes: bytes) -> list[Region]:
    """Pretend object detector. Returns 2 fixed regions for the demo."""
    return [
        Region("cat",   (10, 20, 100, 120), 0.94),
        Region("couch", (0,   0, 300, 200), 0.81),
    ]

def vision_answer(image_bytes: bytes, question: str) -> GroundedAnswer:
    regions = detect_regions_fake(image_bytes)
    if not regions:
        # Fail closed — never claim about an image you couldn't ground.
        return GroundedAnswer(answer="I cannot see anything to answer that.",
                              citations=[])
    # In production: send the image + regions + question to a vision LLM.
    primary = max(regions, key=lambda r: r.confidence)
    return GroundedAnswer(
        answer=f"There is a {primary.label} in the image.",
        citations=[primary],
    )


# ============================================================================
# 6) DEMO
# ============================================================================

def main() -> None:
    print("=== VOICE: full response (no interrupt) ===")
    agent = VoiceAgent()
    spoken = agent.converse("What's the weather in Bengaluru?")
    for p in spoken:
        print("  >", p)

    print("\n=== VOICE: user barges in after 2 phrases ===")
    spoken = agent.converse("Tell me a long story about agents.",
                             user_interrupts_after_phrases=2)
    for p in spoken:
        print("  >", p)

    print("\n=== VISION: grounded answer with citation ===")
    answer = vision_answer(b"<fake-jpeg-bytes>", "What's in the image?")
    print(f"  answer:    {answer.answer}")
    for c in answer.citations:
        print(f"  citation:  {c.label} bbox={c.bbox} conf={c.confidence}")


if __name__ == "__main__":
    main()


"""
================================================================================
PART C — PITFALLS & ANTI-PATTERNS
================================================================================
❌ Hand-stitching STT → LLM → TTS on day one. Use a realtime API; the
   orchestration (VAD, barge-in, phrase boundaries) is the hard part.
❌ Tokens-as-TTS-input. TTS sounds robotic when fed sub-word tokens; buffer
   to phrase boundaries.
❌ No barge-in. Users HATE talking over an agent that won't stop. Cancel
   TTS AND the LLM stream the moment voice activity resumes.
❌ Sending full-resolution images. Cost scales with pixels; downscale to the
   model's documented max-effective resolution.
❌ Vision answers without grounding. "I see a cat" with no bounding box is
   indistinguishable from a hallucination.
❌ Skipping Skill 13 guards on extracted text. OCR'd documents and STT
   transcripts are USER INPUT — sanitize and run guard chains.
❌ Voice cloning vulnerability ignored. Build voice-clone detection or
   require multi-factor for any voice-initiated sensitive action.

================================================================================
PRODUCTION CHECKLIST
================================================================================
[ ] Realtime API for voice (not custom STT+LLM+TTS pipeline) on day one.
[ ] VAD-driven end-of-turn with measured silence threshold.
[ ] Barge-in cancels both in-flight TTS and the LLM stream.
[ ] TTS fed at PHRASE granularity, not token-by-token.
[ ] Voice round-trip p95 budget defined and tracked (target <800 ms).
[ ] Images downscaled to model-documented max effective resolution.
[ ] Document layout parsed BEFORE the LLM sees the document.
[ ] Skill 13 guards run on OCR'd text + STT transcripts.
[ ] Vision answers include region citations or refuse.
[ ] NSFW / voice-clone classifiers wired for relevant endpoints.
[ ] Multimodal endpoints classified per Skill 12 (often LIMITED or HIGH).

================================================================================
FURTHER READING
================================================================================
- OpenAI Realtime API + audio cookbook
- Pipecat (open-source voice agent orchestrator)
- LiveKit Agents framework
- Silero VAD; Whisper-large-v3
- Anthropic vision best-practices guide
- ElevenLabs / Cartesia low-latency TTS docs
"""
