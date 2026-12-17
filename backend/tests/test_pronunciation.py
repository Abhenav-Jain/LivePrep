"""Step 12 tests: pronunciation scoring, consent, and the report pipeline wiring.

Azure Speech is always mocked; these tests never touch the network.
"""
import asyncio
import uuid
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import app
import models
import pronunciation
import repositories
import reports
from auth import AuthenticatedUser, current_user

SENTENCE = (
    "Hello world, I practised English today with my coach and we talked about "
    "my morning routine, my favourite food and my plans for the weekend."
)


def _turn(idx, text, start, end, speaker="user"):
    return SimpleNamespace(
        idx=idx, speaker=speaker, text=text, started_at_ms=start, ended_at_ms=end
    )


def _pcm(seconds: float) -> bytes:
    """Silent PCM of the given length (16 kHz, 16-bit mono = 32 bytes per ms)."""
    return b"\x00" * int(seconds * 1000 * pronunciation.BYTES_PER_MS)


def _utterance(words, *, fluency=80.0, prosody=75.0):
    return {
        "utterances": [{
            "pron_score": 70.0,
            "accuracy": 70.0,
            "fluency": fluency,
            "prosody": prosody,
            "words": [
                {"word": w, "accuracy": score, "error_type": err}
                for w, score, err in words
            ],
        }]
    }


# --------------------------------------------------------------------------- #
# Buffer and slicing
# --------------------------------------------------------------------------- #
def test_audio_buffer_caps_size_and_take_clears():
    buf = pronunciation.AudioBuffer(max_bytes=10)
    assert buf.start_monotonic is None
    buf.append(b"\x01" * 6)
    buf.append(b"\x02" * 8)  # only 4 bytes fit
    assert len(buf) == 10
    assert buf.start_monotonic is not None
    data = buf.take()
    assert data == b"\x01" * 6 + b"\x02" * 4
    assert len(buf) == 0
    assert buf.take() == b""


def test_slice_turn_audio_uses_offset_padding_and_clamps():
    pcm = bytes(range(256)) * 100  # 25600 bytes = 800 ms
    chunk = pronunciation.slice_turn_audio(pcm, 100, 300, offset_ms=50, pad_end_ms=100)
    start = (100 + 50) * pronunciation.BYTES_PER_MS
    end = (300 + 50 + 100) * pronunciation.BYTES_PER_MS
    assert chunk == pcm[start:end]
    # Never reads past the buffer; missing timestamps give nothing.
    assert len(pronunciation.slice_turn_audio(pcm, 700, 900, offset_ms=0)) == len(pcm) - 700 * 32
    assert pronunciation.slice_turn_audio(pcm, None, None) == b""


def test_english_tokens_drops_hinglish_and_punctuation():
    tokens = pronunciation.english_tokens("I was like matlab actually hai, really? Good!")
    assert "matlab" not in tokens
    assert "hai" not in tokens
    assert "actually" in tokens
    assert "really" in tokens


# --------------------------------------------------------------------------- #
# Summary
# --------------------------------------------------------------------------- #
def test_summarize_scores_only_english_words_in_the_transcript():
    turns = [_turn(0, "Hello world banana matlab", 0, 2000)]
    utterances = _utterance([
        ("Hello", 95.0, "None"),
        ("world", 45.0, "Mispronunciation"),
        ("banana", 80.0, "None"),
        ("matlab", 10.0, "Mispronunciation"),   # Hinglish: skipped
        ("zebra", 20.0, "Mispronunciation"),    # not in the transcript: skipped
    ])
    section = pronunciation.summarize(utterances["utterances"], turns)
    assert section["status"] == "ok"
    assert section["score"] == round((95 + 45 + 80) / 3)
    assert section["fluency"] == 80
    assert section["prosody"] == 75
    assert [w["word"] for w in section["words_to_practice"]] == ["world"]
    assert section["words_to_practice"][0]["score"] == 45
    assert section["words_to_practice"][0]["tip"]
    assert section["note"] == pronunciation.OK_NOTE


def test_summarize_skips_when_too_few_clear_words():
    turns = [_turn(0, "Hello world", 0, 1000)]
    utterances = _utterance([("Hello", 90.0, "None"), ("world", 80.0, "None")])
    section = pronunciation.summarize(utterances["utterances"], turns)
    assert section["status"] == "skipped"
    assert section["score"] is None
    assert section["words_to_practice"] == []


# --------------------------------------------------------------------------- #
# Session assessment
# --------------------------------------------------------------------------- #
def test_assess_session_slices_user_turns_and_skips_agent(monkeypatch):
    monkeypatch.setenv("AZURE_SPEECH_KEY", "test-key")
    monkeypatch.setenv("AZURE_SPEECH_REGION", "centralindia")
    calls = []

    def fake_assess(pcm, *, key, region, language, timeout_s):
        calls.append(len(pcm))
        return _utterance([("Hello", 90.0, "None"), ("world", 80.0, "None"), ("banana", 70.0, "None")])

    monkeypatch.setattr(pronunciation, "_assess_utterance", fake_assess)
    turns = [
        _turn(0, "Hello world banana", 1000, 3000),
        _turn(1, "Great, tell me more.", 3500, 5000, speaker="agent"),
        _turn(2, "नमस्ते", 6000, 7000),
    ]
    section = pronunciation.assess_session(_pcm(8), turns, offset_ms=0)
    assert len(calls) == 1  # only the English user turn
    assert calls[0] == (3000 - 1000 + pronunciation._AUDIO_PAD_END_MS) * pronunciation.BYTES_PER_MS
    assert section["status"] == "ok"
    assert section["score"] == 80


def test_assess_session_without_config_or_audio_returns_note(monkeypatch):
    monkeypatch.delenv("AZURE_SPEECH_KEY", raising=False)
    monkeypatch.delenv("AZURE_SPEECH_REGION", raising=False)
    turns = [_turn(0, "Hello world banana", 0, 1000)]
    assert pronunciation.assess_session(_pcm(2), turns)["note"] == pronunciation.NOT_CONFIGURED_NOTE
    monkeypatch.setenv("AZURE_SPEECH_KEY", "test-key")
    monkeypatch.setenv("AZURE_SPEECH_REGION", "centralindia")
    assert pronunciation.assess_session(b"", turns)["note"] == pronunciation.NO_AUDIO_NOTE


def test_assess_session_failure_becomes_failed_note(monkeypatch):
    monkeypatch.setenv("AZURE_SPEECH_KEY", "test-key")
    monkeypatch.setenv("AZURE_SPEECH_REGION", "centralindia")
    monkeypatch.setattr(pronunciation, "_assess_utterance", lambda *a, **k: None)
    section = pronunciation.assess_session(_pcm(2), [_turn(0, "Hello world banana", 0, 1000)])
    assert section["status"] == "failed"
    assert section["score"] is None
    assert section["note"] == pronunciation.FAILED_NOTE


# --------------------------------------------------------------------------- #
# Pipeline integration
# --------------------------------------------------------------------------- #
def _fake_analysis():
    return reports.ReportAnalysis.model_validate({
        "scores": {"fluency": 60, "vocabulary": 70, "grammar": 50, "communication": 80, "pace": 90},
        "estimated_cefr": "B1",
        "summary": "You communicated clearly.",
        "strengths": ["Clear structure", "Good examples", "Calm tone"],
        "grammar_mistakes": [],
        "words_to_upgrade": [],
        "communication_feedback": {"clarity": 75, "structure": 70, "confidence": 65, "comments": "Clear ideas."},
        "action_plan": [{"step": f"Step {i}", "daily_exercise": "Practise"} for i in range(1, 6)],
        "next_session_focus": "Keep practising.",
    })


def _seed_with_consent(ws_db, *, consent=True):
    user_id = uuid.uuid4()

    async def _run():
        async with ws_db() as db:
            await repositories.upsert_profile(
                db, user_id=user_id,
                data={"display_name": "Test", "goal": "fluency", "level": "beginner",
                      "pronunciation_consent": consent},
            )
            session = await repositories.create_session(db, user_id=user_id, scenario="free_talk")
            for i in range(2):
                await repositories.add_turn(
                    db, user_id=user_id, session_id=session.id, idx=i, speaker="user",
                    text=SENTENCE, started_at_ms=1000 + i * 10_000, ended_at_ms=9000 + i * 10_000,
                )
            await repositories.finish_session(
                db, user_id=user_id, session_id=session.id, duration_s=40, status="completed"
            )
            await db.commit()
            return session.id

    return user_id, asyncio.run(_run())


def _read_report(ws_db, session_id):
    from sqlalchemy import select

    async def _run():
        async with ws_db() as db:
            res = await db.execute(select(models.Report).where(models.Report.session_id == session_id))
            return res.scalar_one_or_none()

    return asyncio.run(_run())


def _patch_pipeline(monkeypatch, *, score=82.0, mispronounced="routine"):
    monkeypatch.setenv("AZURE_SPEECH_KEY", "test-key")
    monkeypatch.setenv("AZURE_SPEECH_REGION", "centralindia")
    monkeypatch.setenv("REPORT_MODEL", "test-text-model")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")

    async def fake_analyze(**kwargs):
        return _fake_analysis()

    def fake_assess(pcm, *, key, region, language, timeout_s):
        return _utterance([
            ("Hello", 95.0, "None"),
            ("world", score, "None"),
            ("practised", 88.0, "None"),
            (mispronounced, 40.0, "Mispronunciation"),
        ])

    monkeypatch.setattr(reports, "analyze_transcript", fake_analyze)
    monkeypatch.setattr(pronunciation, "_assess_utterance", fake_assess)


def test_pipeline_scores_pronunciation_when_opted_in_and_keeps_it_on_retry(ws_db, monkeypatch):
    _patch_pipeline(monkeypatch, score=92.0, mispronounced="weekend")
    user_id, session_id = _seed_with_consent(ws_db, consent=True)
    audio = _pcm(30)

    status = asyncio.run(reports.run_report_pipeline(
        user_id=user_id, session_id=session_id, session_factory=ws_db,
        audio_pcm=audio, audio_offset_ms=0,
    ))
    assert status == "ready"
    row = _read_report(ws_db, session_id)
    report = row.report_json
    expected = round((95 + 92 + 88 + 40) / 4)
    assert report["scores"]["pronunciation"] == expected
    assert report["pronunciation"]["status"] == "ok"
    assert [w["word"] for w in report["pronunciation"]["words_to_practice"]] == ["weekend"]
    assert report["notes"]["pronunciation"] == pronunciation.OK_NOTE

    # Retry without audio (it was deleted): the score from the first run is kept.
    status = asyncio.run(reports.run_report_pipeline(
        user_id=user_id, session_id=session_id, session_factory=ws_db,
    ))
    assert status == "ready"
    again = _read_report(ws_db, session_id).report_json
    assert again["scores"]["pronunciation"] == expected
    assert again["pronunciation"]["status"] == "ok"


def test_pipeline_leaves_pronunciation_off_without_consent(ws_db, monkeypatch):
    _patch_pipeline(monkeypatch)
    user_id, session_id = _seed_with_consent(ws_db, consent=False)

    status = asyncio.run(reports.run_report_pipeline(
        user_id=user_id, session_id=session_id, session_factory=ws_db,
        audio_pcm=_pcm(30), audio_offset_ms=0,
    ))
    assert status == "ready"
    report = _read_report(ws_db, session_id).report_json
    assert report["scores"]["pronunciation"] is None
    assert report["pronunciation"]["status"] == "off"
    assert report["notes"]["pronunciation"] == reports.PRONUNCIATION_NOTE


# --------------------------------------------------------------------------- #
# Consent endpoint
# --------------------------------------------------------------------------- #
def test_pronunciation_consent_endpoint_requires_auth_and_toggles(ws_db):
    client = TestClient(app.app)
    assert client.put("/api/me/pronunciation", json={"enabled": True}).status_code == 401

    user_id = uuid.uuid4()
    app.app.dependency_overrides[current_user] = lambda: AuthenticatedUser(user_id=user_id)
    try:
        bad = client.put("/api/me/pronunciation", json={"enabled": "yes"})
        assert bad.status_code == 422

        on = client.put("/api/me/pronunciation", json={"enabled": True})
        assert on.status_code == 200
        assert on.json()["pronunciation_consent"] is True

        me = client.get("/api/me")
        assert me.status_code == 200
        assert me.json()["profile"]["pronunciation_consent"] is True

        off = client.put("/api/me/pronunciation", json={"enabled": False})
        assert off.status_code == 200
        assert off.json()["pronunciation_consent"] is False
    finally:
        app.app.dependency_overrides.clear()
