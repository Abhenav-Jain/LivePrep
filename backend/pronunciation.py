"""Pronunciation assessment (Step 12) with Azure AI Speech.

How it works:
* The browser already streams microphone audio (16 kHz, 16-bit mono PCM) to the server
  for the live call. When the user has turned on the pronunciation check, the server
  keeps a copy of that audio in memory for the length of the call.
* After the call ends, each user turn is cut from the buffer (using the turn timestamps)
  and scored by Azure Speech Pronunciation Assessment (unscripted, word granularity).
* The audio is then dropped: it is never written to a database, a disk or object
  storage. Only the scores and a short list of words to practise are kept.

Only English words that also appear in the session transcript are scored, so Hindi or
Hinglish words do not drag the score down or show up as "mispronounced".
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from typing import Any, Optional, Sequence

logger = logging.getLogger("liveprep-pronunciation")

# 16 kHz, 16-bit mono PCM = 32 bytes per millisecond.
BYTES_PER_MS = 32

MIN_SCORED_WORDS = 3          # fewer English words than this: no score
MISPRONOUNCED_BELOW = 60      # same threshold Azure uses for "Mispronunciation"
MAX_WORDS_TO_PRACTICE = 8
_AUDIO_PAD_END_MS = 500       # transcript end lags the real end of speech a little
_DEFAULT_TIMEOUT_S = 60.0

OFF_NOTE = "Pronunciation check is off. Turn it on in Settings before your next call."
NO_AUDIO_NOTE = "Audio was not available for pronunciation scoring."
NOT_CONFIGURED_NOTE = "Pronunciation check is on, but the speech service is not set up on the server."
FEW_WORDS_NOTE = "Not enough clear English speech to score pronunciation in this session."
FAILED_NOTE = "Pronunciation check could not run this time. It will try again on your next call."
OK_NOTE = "Scored from your English words only. Hindi and Hinglish words are not scored."

_WORD_RE = re.compile(r"[A-Za-z]+(?:['\u2019][A-Za-z]+)?")

# Very common Hindi/Hinglish words written in Latin letters. They are skipped so a
# Hindi word is never reported as an English word to practise.
_HINGLISH_WORDS = frozenset(
    """
    acha achha accha arre arey aur bhai bas bohot bahut bhi bi bus chahiye
    hai hain hain hum ho hoga hoon hua hui hun ka kal kar karna karo kaise kaisa
    karta karte karti kuch kya kyun koi kaun kab kahan ki ko kuch log matlab mein
    mai main mujhe mera meri mera na nahi nahin namaste phir raha rahi rahe
    sab sahi se sirf tha thik theek the thi tho to toh tum tumhara us use wala
    wali wale wo woh ya yaar ye yeh zyada
    """.split()
)


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
def _azure_config() -> tuple[str, str, str, float]:
    key = os.getenv("AZURE_SPEECH_KEY", "").strip()
    region = os.getenv("AZURE_SPEECH_REGION", "").strip()
    language = os.getenv("AZURE_SPEECH_LANGUAGE", "en-US").strip() or "en-US"
    try:
        timeout_s = float(os.getenv("AZURE_SPEECH_TIMEOUT_SECONDS", str(_DEFAULT_TIMEOUT_S)))
    except ValueError:
        timeout_s = _DEFAULT_TIMEOUT_S
    return key, region, language, timeout_s


def is_configured() -> bool:
    """True when the Azure Speech key and region are present."""
    key, region, _, _ = _azure_config()
    return bool(key and region)


# --------------------------------------------------------------------------- #
# In-memory audio buffer (one per session, freed after the report job)
# --------------------------------------------------------------------------- #
class AudioBuffer:
    """Holds a session's microphone audio in memory. Nothing is written to disk."""

    def __init__(self, max_bytes: int) -> None:
        self._buf = bytearray()
        self._max_bytes = max(0, int(max_bytes))
        self._start: Optional[float] = None
        self._truncated = False

    @property
    def start_monotonic(self) -> Optional[float]:
        return self._start

    def __len__(self) -> int:
        return len(self._buf)

    def append(self, data: bytes) -> None:
        """Add one PCM chunk. Safe to call from the audio forwarding loop."""
        if not data:
            return
        if self._start is None:
            self._start = time.monotonic()
        room = self._max_bytes - len(self._buf)
        if room <= 0:
            if not self._truncated:
                self._truncated = True
                logger.info("Audio buffer limit reached (%d bytes); further audio is ignored", self._max_bytes)
            return
        self._buf.extend(data[:room])

    def take(self) -> bytes:
        """Return the audio and drop the in-memory copy."""
        data = bytes(self._buf)
        self._buf.clear()
        return data


def max_audio_bytes_from_env() -> int:
    try:
        megabytes = float(os.getenv("PRONUNCIATION_MAX_AUDIO_MB", "50"))
    except ValueError:
        megabytes = 50.0
    return max(1, int(megabytes * 1024 * 1024))


# --------------------------------------------------------------------------- #
# Turn slicing and text filtering
# --------------------------------------------------------------------------- #
def slice_turn_audio(
    pcm: bytes,
    started_ms: Optional[int],
    ended_ms: Optional[int],
    *,
    offset_ms: int = 0,
    pad_end_ms: int = _AUDIO_PAD_END_MS,
) -> bytes:
    """Cut one turn out of the session audio buffer.

    ``offset_ms`` maps turn timestamps (relative to the first transcript fragment) onto
    the audio buffer (relative to the first audio chunk). Returns b"" when the turn has
    no timestamps or falls outside the buffer.
    """
    if started_ms is None or ended_ms is None:
        return b""
    start_ms = max(0, int(started_ms) + int(offset_ms))
    end_ms = int(ended_ms) + int(offset_ms) + int(pad_end_ms)
    if end_ms <= start_ms:
        return b""
    start = min(len(pcm), start_ms * BYTES_PER_MS)
    end = min(len(pcm), end_ms * BYTES_PER_MS)
    start -= start % 2  # keep whole 16-bit samples
    end -= end % 2
    if end <= start:
        return b""
    return bytes(pcm[start:end])


def english_tokens(text: str) -> list[str]:
    """Lower-case English words in a turn (Hindi/Hinglish words removed)."""
    return [
        token.lower()
        for token in _WORD_RE.findall(text or "")
        if token.lower() not in _HINGLISH_WORDS
    ]


def _user_turns(turns: Sequence[Any]) -> list[Any]:
    return [t for t in turns if getattr(t, "speaker", None) == "user"]


# --------------------------------------------------------------------------- #
# Azure Speech call (blocking; always called from a worker thread)
# --------------------------------------------------------------------------- #
def _clean_error_type(error_type: Any) -> str:
    text = str(getattr(error_type, "value", error_type) or "None")
    return text.rsplit(".", 1)[-1]


def _assess_utterance(
    pcm: bytes, *, key: str, region: str, language: str, timeout_s: float = _DEFAULT_TIMEOUT_S
) -> Optional[dict]:
    """Score one audio chunk (unscripted). Returns None when Azure gives nothing."""
    try:
        import azure.cognitiveservices.speech as speechsdk
    except Exception as exc:  # noqa: BLE001
        logger.error("Azure Speech SDK is not available: %s", type(exc).__name__)
        return None

    speech_config = speechsdk.SpeechConfig(subscription=key, region=region)
    speech_config.speech_recognition_language = language
    stream_format = speechsdk.audio.AudioStreamFormat(samples_per_second=16000, bits_per_sample=16, channels=1)
    push_stream = speechsdk.audio.PushAudioInputStream(stream_format=stream_format)
    audio_config = speechsdk.audio.AudioConfig(stream=push_stream)
    recognizer = speechsdk.SpeechRecognizer(speech_config=speech_config, audio_config=audio_config)

    pron_config = speechsdk.PronunciationAssessmentConfig(
        reference_text="",
        grading_system=speechsdk.PronunciationAssessmentGradingSystem.HundredMark,
        granularity=speechsdk.PronunciationAssessmentGranularity.Word,
        enable_miscue=False,
    )
    try:
        pron_config.enable_prosody_assessment()
    except Exception:  # noqa: BLE001
        pass
    pron_config.apply_to(recognizer)

    utterances: list[dict] = []
    errors: list[str] = []
    done = threading.Event()

    def on_recognized(evt) -> None:
        try:
            if evt.result.reason != speechsdk.ResultReason.RecognizedSpeech:
                return
            result = speechsdk.PronunciationAssessmentResult(evt.result)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not read a pronunciation result: %s", type(exc).__name__)
            return
        words = []
        for word in result.words or []:
            try:
                accuracy = float(word.accuracy_score)
            except (TypeError, ValueError):
                continue
            words.append({
                "word": str(word.word or ""),
                "accuracy": accuracy,
                "error_type": _clean_error_type(getattr(word, "error_type", "None")),
            })
        if not words:
            return

        def _num(value):
            try:
                return float(value)
            except (TypeError, ValueError):
                return None

        utterances.append({
            "pron_score": _num(getattr(result, "pronunciation_score", None)),
            "accuracy": _num(getattr(result, "accuracy_score", None)),
            "fluency": _num(getattr(result, "fluency_score", None)),
            "prosody": _num(getattr(result, "prosody_score", None)),
            "words": words,
        })

    def on_canceled(evt) -> None:
        try:
            if evt.reason == speechsdk.CancellationReason.Error:
                errors.append(str(evt.error_details or "canceled"))
        finally:
            done.set()

    recognizer.recognized.connect(on_recognized)
    recognizer.canceled.connect(on_canceled)
    recognizer.session_stopped.connect(lambda evt: done.set())

    try:
        recognizer.start_continuous_recognition()
        push_stream.write(pcm)
        push_stream.close()
        if not done.wait(timeout=timeout_s):
            logger.warning("Pronunciation assessment timed out after %.0fs", timeout_s)
    except Exception as exc:  # noqa: BLE001
        logger.error("Pronunciation assessment call failed: %s", type(exc).__name__)
        errors.append(type(exc).__name__)
    finally:
        try:
            recognizer.stop_continuous_recognition()
        except Exception:  # noqa: BLE001
            pass

    if errors and not utterances:
        # Error details are short service messages, never audio or transcript text.
        logger.warning("Pronunciation assessment returned an error: %s", errors[0][:200])
        return None
    if not utterances:
        return None
    return {"utterances": utterances}


# --------------------------------------------------------------------------- #
# Aggregation
# --------------------------------------------------------------------------- #
def _mean(values: Sequence[float]) -> Optional[float]:
    nums = [v for v in values if isinstance(v, (int, float))]
    if not nums:
        return None
    return sum(nums) / len(nums)


def _tip_for(accuracy: float) -> str:
    if accuracy < 40:
        return "Listen to the word and say it slowly, one sound at a time."
    return "Say it slowly and clearly, and stress the right part of the word."


def summarize(utterances: Sequence[dict], turns: Sequence[Any]) -> dict:
    """Turn Azure results into the report section. Pure function, easy to test."""
    english = set()
    for turn in _user_turns(turns):
        english.update(english_tokens(getattr(turn, "text", "")))

    # Worst accuracy per distinct English word across the whole session.
    worst: dict[str, dict] = {}
    scored_count = 0
    for utterance in utterances or []:
        for word in utterance.get("words") or []:
            tokens = _WORD_RE.findall(str(word.get("word", "")))
            if not tokens:
                continue
            token = tokens[0].lower()
            if token not in english or token in _HINGLISH_WORDS:
                continue
            try:
                accuracy = float(word.get("accuracy"))
            except (TypeError, ValueError):
                continue
            scored_count += 1
            current = worst.get(token)
            if current is None or accuracy < current["accuracy"]:
                worst[token] = {
                    "word": tokens[0],
                    "accuracy": accuracy,
                    "error_type": str(word.get("error_type") or "None"),
                }

    if scored_count < MIN_SCORED_WORDS:
        return {
            "status": "skipped",
            "score": None,
            "note": FEW_WORDS_NOTE,
            "words_to_practice": [],
        }

    accuracy_mean = _mean([w["accuracy"] for w in worst.values()])
    score = int(round(accuracy_mean)) if accuracy_mean is not None else None
    fluency = _mean([u.get("fluency") for u in utterances or []])
    prosody = _mean([u.get("prosody") for u in utterances or []])

    flagged = [
        w for w in worst.values()
        if w["accuracy"] < MISPRONOUNCED_BELOW
        or "mispronunciation" in w["error_type"].lower()
    ]
    flagged.sort(key=lambda w: (w["accuracy"], w["word"].lower()))
    words_to_practice = [
        {"word": w["word"], "score": int(round(w["accuracy"])), "tip": _tip_for(w["accuracy"])}
        for w in flagged[:MAX_WORDS_TO_PRACTICE]
    ]

    return {
        "status": "ok",
        "score": score,
        "accuracy": int(round(accuracy_mean)) if accuracy_mean is not None else None,
        "fluency": int(round(fluency)) if fluency is not None else None,
        "prosody": int(round(prosody)) if prosody is not None else None,
        "word_count": len(worst),
        "words_to_practice": words_to_practice,
        "note": OK_NOTE,
    }


# --------------------------------------------------------------------------- #
# Session-level entry point
# --------------------------------------------------------------------------- #
def assess_session(
    audio_pcm: bytes,
    turns: Sequence[Any],
    *,
    offset_ms: int = 0,
) -> dict:
    """Score a session's user turns. Blocking: call it in a worker thread.

    Never raises: any failure becomes a short note in the report.
    """
    key, region, language, timeout_s = _azure_config()
    if not is_configured():
        return {"status": "unavailable", "score": None, "note": NOT_CONFIGURED_NOTE, "words_to_practice": []}
    if not audio_pcm:
        return {"status": "unavailable", "score": None, "note": NO_AUDIO_NOTE, "words_to_practice": []}

    utterances: list[dict] = []
    try:
        for turn in _user_turns(turns):
            text = getattr(turn, "text", "") or ""
            if len(english_tokens(text)) < 1:
                continue  # nothing English to score in this turn
            chunk = slice_turn_audio(
                audio_pcm,
                getattr(turn, "started_at_ms", None),
                getattr(turn, "ended_at_ms", None),
                offset_ms=offset_ms,
            )
            if len(chunk) < BYTES_PER_MS * 300:  # under 0.3 s: not worth a request
                continue
            result = _assess_utterance(
                chunk, key=key, region=region, language=language, timeout_s=timeout_s
            )
            if result:
                utterances.extend(result.get("utterances") or [])
    except Exception as exc:  # noqa: BLE001
        logger.error("Pronunciation assessment failed: %s", type(exc).__name__)
        return {"status": "failed", "score": None, "note": FAILED_NOTE, "words_to_practice": []}

    if not utterances:
        return {"status": "failed", "score": None, "note": FAILED_NOTE, "words_to_practice": []}
    return summarize(utterances, turns)


def off_section() -> dict:
    return {"status": "off", "score": None, "note": OFF_NOTE, "words_to_practice": []}
