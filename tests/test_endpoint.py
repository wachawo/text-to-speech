#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tests for the /api/tts and /api/voices endpoints, success and error paths."""

import json

from libs.exceptions import EngineNotAvailableError, TTSException

INTERNAL_MARKER = "INTERNAL-MARKER-9876"


def test_tts_post_success_wav(client):
    """A well-formed POST returns audio with an audio mimetype and a real payload."""
    resp = client.post("/api/tts", json={"text": "hello"})
    assert resp.status_code == 200
    assert resp.mimetype in ("audio/wav", "audio/mpeg")
    assert len(resp.data) > 44  # WAV header + samples


def test_tts_get_success(client):
    """The GET variant accepts the text as a query parameter."""
    resp = client.get("/api/tts?text=hi")
    assert resp.status_code == 200


def test_tts_empty_text_400(client):
    """An empty text field is rejected as a bad request."""
    resp = client.post("/api/tts", json={"text": ""})
    assert resp.status_code == 400
    body = resp.get_json()
    assert set(body.keys()) == {"error", "message", "request_id"}
    assert body["error"] == "Bad Request"
    assert body["message"] == "text: Length must be between 1 and 1000000."


def test_tts_missing_text_400(client):
    """A body without a text field is rejected as a bad request."""
    resp = client.post("/api/tts", json={})
    assert resp.status_code == 400
    body = resp.get_json()
    assert set(body.keys()) == {"error", "message", "request_id"}
    assert body["message"] == "text: Missing data for required field."


def test_tts_text_too_long_400(client):
    """Text above the 1M character ceiling is rejected before synthesis."""
    resp = client.post("/api/tts", json={"text": "a" * 1_000_001})
    assert resp.status_code == 400
    body = resp.get_json()
    assert set(body.keys()) == {"error", "message", "request_id"}
    assert body["message"].startswith("text: ")


def test_tts_long_text_under_limit_ok(client):
    """Text under 1M chars passes validation — chunking is downstream."""
    resp = client.post("/api/tts", json={"text": "a" * 50_000})
    assert resp.status_code == 200


def test_tts_invalid_language_400(client):
    """A language that is not a two-letter code is rejected."""
    resp = client.post("/api/tts", json={"text": "hi", "language": "english"})
    assert resp.status_code == 400
    body = resp.get_json()
    assert set(body.keys()) == {"error", "message", "request_id"}
    assert body["message"].startswith("language: ")


def test_tts_engine_not_available_503(client, monkeypatch, app_module):
    """A missing engine maps to 503 Service Unavailable rather than a 500."""

    def boom(text, engine=None, language=None, voice=None):
        """Stand in for synthesis and report the engine as not installed."""
        raise EngineNotAvailableError("Engine xyz not installed")

    monkeypatch.setattr(app_module, "text_to_speech_bytes", boom)
    resp = client.post("/api/tts", json={"text": "hi", "engine": "xyz"})
    assert resp.status_code == 503
    body = resp.get_json()
    assert set(body.keys()) == {"error", "request_id"}
    assert body["error"] == "Service Unavailable"


def test_tts_internal_failure_no_leak(client, monkeypatch, app_module):
    """Critical regression guard: internals must not appear in the body."""

    def boom(text, engine=None, language=None, voice=None):
        """Stand in for synthesis and fail with an internal marker in the message."""
        raise TTSException(INTERNAL_MARKER)

    monkeypatch.setattr(app_module, "text_to_speech_bytes", boom)
    resp = client.post("/api/tts", json={"text": "hi"})
    assert resp.status_code == 500
    body_bytes = resp.get_data()
    body_str = body_bytes.decode("utf-8", errors="replace")
    assert INTERNAL_MARKER not in body_str
    assert "TTSException" not in body_str
    body = resp.get_json()
    assert set(body.keys()) == {"error", "request_id"}
    assert body["error"] == "TTS failed"


def test_tts_unexpected_exception_no_leak(client, monkeypatch, app_module):
    """A non-TTS exception is also masked behind a generic 500 body."""

    def boom(text, engine=None, language=None, voice=None):
        """Stand in for synthesis and fail with an unexpected RuntimeError."""
        raise RuntimeError(INTERNAL_MARKER)

    monkeypatch.setattr(app_module, "text_to_speech_bytes", boom)
    resp = client.post("/api/tts", json={"text": "hi"})
    assert resp.status_code == 500
    body_str = resp.get_data().decode("utf-8", errors="replace")
    assert INTERNAL_MARKER not in body_str
    assert "RuntimeError" not in body_str
    body = resp.get_json()
    assert set(body.keys()) == {"error", "request_id"}
    assert body["error"] == "Internal Server Error"


def test_tts_voice_accepted_and_passed_through(client, monkeypatch, app_module):
    """The optional `voice` field is accepted and forwarded to the engine."""
    captured = {}

    def capture(text, engine=None, language=None, voice=None):
        """Record the voice argument and return a minimal WAV-looking blob."""
        captured["voice"] = voice
        return b"RIFF" + b"\x00" * 40

    monkeypatch.setattr(app_module, "text_to_speech_bytes", capture)
    resp = client.post(
        "/api/tts",
        json={"text": "hi", "engine": "silerotts", "language": "ru", "voice": "baya"},
    )
    assert resp.status_code == 200
    assert captured["voice"] == "baya"


def test_voices_endpoint_lists_voices(client, monkeypatch, app_module):
    """/api/voices echoes the requested engine and language with the voice catalogue."""
    monkeypatch.setattr(
        app_module,
        "get_engine_voices",
        lambda engine, language: {"voices": ["aidar", "baya", "kseniya"], "default": "aidar"},
    )
    resp = client.get("/api/voices?engine=silerotts&language=ru")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["engine"] == "silerotts"
    assert body["language"] == "ru"
    assert body["voices"] == ["aidar", "baya", "kseniya"]
    assert body["default"] == "aidar"


def test_voices_endpoint_lowercases_the_language_like_synthesis(client, monkeypatch, app_module):
    """language=RU lists the ru voices, the same ones /api/tts accepts for RU, not the English fallback."""
    asked = []

    def fake_voices(engine, language):
        """Record the language the engine is asked for."""
        asked.append(language)
        return {"voices": ["baya"], "default": "baya"}

    monkeypatch.setattr(app_module, "get_engine_voices", fake_voices)
    resp = client.get("/api/voices?engine=silerotts&language=RU")
    assert resp.status_code == 200
    assert asked == ["ru"]
    assert resp.get_json()["language"] == "ru"


def test_voices_endpoint_validates_the_query(client, monkeypatch, app_module):
    """The listing takes its query through VoicesQuerySchema: a 3-letter language is a 400, an empty one the default."""
    monkeypatch.setattr(app_module, "get_engine_voices", lambda engine, language: {"voices": [], "default": None})
    assert client.get("/api/voices?engine=silerotts&language=rus").status_code == 400
    resp = client.get("/api/voices?engine=silerotts&language=")
    assert resp.status_code == 200
    assert resp.get_json()["language"] == app_module.TTS_LANGUAGE_DEFAULT


def test_voices_endpoint_answers_503_for_an_engine_that_cannot_import(client, monkeypatch):
    """An engine module whose top-level import fails is unavailable (503), not a 500 with a traceback."""
    import engines

    monkeypatch.setattr(engines, "get_engine_module_path", lambda name: engines.Path(f"{name}.py"))
    resp = client.get("/api/voices?engine=nosuchdep")
    assert resp.status_code == 503


def test_json_keeps_the_key_order_of_the_route(app_module):
    """Responses list keys in the order the route builds them, on Flask 2.3 and 3.x alike."""
    body = app_module.app.json.dumps({"status": "ok", "engine": "gtts", "available": 1})
    assert list(json.loads(body)) == ["status", "engine", "available"]
