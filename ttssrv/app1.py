#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Flask TTS server that preloads engines and exposes an HTTP API for synthesis.

`init_engine_pool()` warms up the configured engines and seeds a `queue.Queue`
with N tokens used purely as a concurrency semaphore: every request acquires a
token, synthesizes through `libs.api.text_to_speech_bytes` (which hits the
engine-level model cache), then releases it. Heavy model loading therefore
happens once at startup rather than per request, and this module stays a thin
HTTP veneer over the same offline pipeline that `ttsgen` drives.
"""

import asyncio
import hmac
import io
import logging
import os
import queue
import re
import sys
import threading
import time
import traceback
import uuid
import warnings
import wave
from datetime import date, datetime
from functools import wraps
from pathlib import Path

import pytz
import werkzeug.exceptions
from flask import Flask, Response, abort, g, jsonify, request, send_file, stream_with_context
from flask.json.provider import DefaultJSONProvider
from flask_cors import CORS
from marshmallow import ValidationError as MarshmallowValidationError
from werkzeug.middleware.proxy_fix import ProxyFix

# Local imports — project root must be on sys.path so engines/ and libs/ resolve
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from engines import get_available_engines, get_engine_voices, get_supported_engines  # noqa: E402
from libs.api import text_to_speech_bytes  # noqa: E402
from libs.audio import audio_format, audio_mime  # noqa: E402
from libs.cli import chunk_text  # noqa: E402
from libs.config import load_config  # noqa: E402
from libs.exceptions import (  # noqa: E402
    CustomError,
    EngineNotAvailableError,
    TTSException,
    ValidationError,
)
from libs.logjson import JsonFormatter  # noqa: E402
from libs.models import collect_engine_rows  # noqa: E402
from libs.sample_resolver import (  # noqa: E402
    describe_sample_files,
    get_samples_dir,
    list_sample_files,
    sample_path_for_voice,
)
from libs.tempfiles import safe_unlink  # noqa: E402
from libs.tools import validate_language  # noqa: E402
from ttssrv import history, metrics  # noqa: E402
from ttssrv.openai_compat import (  # noqa: E402
    OpenAIRequestError,
    error_body,
    map_model_name,
    map_voice_name,
    prepare_audio,
    validation_error_body,
)
from ttssrv.streaming import streaming_wav_header, wav_data, wav_params  # noqa: E402
from ttssrv.validators import (  # noqa: E402
    HistoryCreateSchema,
    HistoryListSchema,
    SpeechRequestSchema,
    TtsRequestSchema,
    VoicesQuerySchema,
    VoiceUploadSchema,
)

# Shell env > ./ttsgen.conf > ~/.config/ttsgen.conf > ./.env.local > ./.env, cwd only.
load_config()

# Config
TRUE_VALUES = ("1", "true", "yes", "on", "enabled")
TTS_HOST = os.getenv("TTS_HOST", "0.0.0.0")
TTS_PORT = int(os.getenv("TTS_PORT", "5052"))
TTS_DEBUG = os.getenv("TTS_DEBUG", "False").lower() in TRUE_VALUES
# text: the human format shared with nginx; json: one object per line with request_id and the synthesis fields.
TTS_LOG_FORMAT = os.getenv("TTS_LOG_FORMAT", "text").strip().lower()
TTS_TOKENS = {t.strip() for t in os.getenv("TTS_TOKENS", "").split(",") if t.strip()}
TTS_POOL_SIZE = int(os.getenv("TTS_POOL_SIZE", "1"))
# Synthesis requests allowed to wait for a free pool slot; any more are answered 503 at once.
TTS_QUEUE_SIZE = int(os.getenv("TTS_QUEUE_SIZE", "8"))
# Threads the WSGI bridge keeps beyond the synthesis ones, so health, history,
# voices and models never queue behind a full pool.
LIGHT_THREADS = 8
CORS_ORIGINS = [o.strip() for o in os.getenv("CORS_ORIGINS", "*").split(",") if o.strip()]
# Hard cap on request body size — Marshmallow validates `text` after parsing,
# so without this Werkzeug would buffer arbitrarily large bodies into memory.
TTS_MAX_BODY_BYTES = int(os.getenv("TTS_MAX_BODY_BYTES", str(2 * 1024 * 1024)))
# Voice samples are uploaded as multipart WAV and need a larger cap than JSON text.
TTS_MAX_SAMPLE_BYTES = int(os.getenv("TTS_MAX_SAMPLE_BYTES", str(16 * 1024 * 1024)))
# Ceiling on the number of voice samples, so an authenticated client cannot fill the disk one upload at a time.
TTS_MAX_SAMPLES = int(os.getenv("TTS_MAX_SAMPLES", "100"))
# Werkzeug enforces a single body cap for every route, so it is the larger of the
# two; check_body_size() holds every route but the sample upload to TTS_MAX_BODY_BYTES.
MAX_CONTENT_LENGTH = max(TTS_MAX_BODY_BYTES, TTS_MAX_SAMPLE_BYTES)
# The endpoint that takes the larger cap.
SAMPLE_UPLOAD_ENDPOINT = "voices_upload"
# Generation history: audio files plus JSON sidecars, pruned to TTS_HISTORY_MAX on write.
TTS_HISTORY_DIR = os.getenv("TTS_HISTORY_DIR", "data/history")
TTS_HISTORY_MAX = int(os.getenv("TTS_HISTORY_MAX", "200"))
# TTS_ENGINES is the set to install + preload at startup (comma-separated).
# TTS_ENGINE stays the default for requests that omit `engine`. If TTS_ENGINE
# is unset it falls back to the first preloaded engine; if TTS_ENGINES is unset
# it falls back to the single default engine.
TTS_ENGINES = [e.strip() for e in os.getenv("TTS_ENGINES", "").split(",") if e.strip()]
TTS_ENGINE_DEFAULT = os.getenv("TTS_ENGINE") or (TTS_ENGINES[0] if TTS_ENGINES else "gtts")
if not TTS_ENGINES:
    TTS_ENGINES = [TTS_ENGINE_DEFAULT]
TTS_LANGUAGE_DEFAULT = os.getenv("TTS_LANGUAGE", "en")
TTS_STREAM_MAX_CHARS = int(os.getenv("TTS_STREAM_MAX_CHARS", "200"))
TIMEZONE = pytz.timezone(os.getenv("TZ", "America/New_York"))
DATETIME_FMT = "%Y-%m-%d %H:%M:%S"
# An X-Request-Id a client sends is kept when it looks like one; anything else is replaced.
REQUEST_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}\Z")
# Routes polled by probes and scrapers: their request line is logged at debug level.
QUIET_PATHS = ("/api/health", "/api/metrics", "/metrics")

# Logging
LOG_HANDLER = logging.StreamHandler()
# basicConfig leaves a handler that already has a formatter alone, so the text
# format below only reaches the handler when no JsonFormatter was set on it.
if TTS_LOG_FORMAT == "json":
    LOG_HANDLER.setFormatter(JsonFormatter())
LOGGING = {
    "handlers": [LOG_HANDLER],
    "format": "%(asctime)s.%(msecs)03d [%(levelname)s]: (%(name)s.%(funcName)s) %(message)s",
    "level": logging.DEBUG if TTS_DEBUG else logging.INFO,
    "datefmt": "%Y-%m-%d %H:%M:%S",
}
logging.basicConfig(**LOGGING)  # type: ignore[arg-type]
logger = logging.getLogger(__name__)

# Engine pool — semaphore tokens; the actual model is cached inside engine module
# (see engines/coquitts.py:TTS_CACHE). Pool limits concurrent synthesis calls.
ENGINE_POOL: queue.Queue = queue.Queue()
# Permits to wait for a pool slot: bounds how many server threads a burst of
# /api/tts requests can hold while they wait.
WAIT_QUEUE = threading.Semaphore(TTS_QUEUE_SIZE)
# Requests in flight behind watch_disconnects(): one Event per request, set once
# its client has gone, found through the id the wrapper puts in DISCONNECT_HEADER.
DISCONNECT_HEADER = "X-TTS-Disconnect-Id"
DISCONNECT_EVENTS: dict[str, threading.Event] = {}


# A short word per server language for the warmup: an engine that refuses
# text it cannot pronounce (Silero, Qwen) would refuse "." and stay cold.
WARMUP_TEXTS = {
    "en": "Hello.",
    "ru": "Привет.",
    "uk": "Привіт.",
    "de": "Hallo.",
    "fr": "Bonjour.",
    "es": "Hola.",
    "it": "Ciao.",
    "pt": "Olá.",
    "zh": "你好。",
    "ja": "こんにちは。",
    "ko": "안녕하세요.",
}


def init_engine_pool(size: int = TTS_POOL_SIZE) -> None:
    """Warm each preloaded engine cache and seed pool with N tokens.

    The pool is a single shared semaphore — it caps total concurrent synthesis
    across all engines, not per engine. Heavy models stay resident in their
    own module caches (e.g. engines/coquitts.py:TTS_CACHE), so a warmed engine
    answers later requests without reloading.

    Args:
        size: Number of pool tokens to seed; anything below 1 disables both the
            warmup and the concurrency cap.
    """
    if size < 1:
        logger.info("TTS_POOL_SIZE=0 → unlimited concurrency, no warmup")
        return

    warmup_text = WARMUP_TEXTS.get(TTS_LANGUAGE_DEFAULT, WARMUP_TEXTS["en"])
    for engine in TTS_ENGINES:
        if engine in ("gtts", "pyttsx3"):
            # Nothing to load for these, so they count as warm from the start.
            metrics.set_warm(engine, True)
            continue
        logger.info(f"Warming up {engine}...")
        start_time = time.monotonic()
        try:
            # Through synthesize(), so the warmup logs its Synthesis line and
            # counts in /metrics by the same rules as a request: a
            # ValidationError is not an engine failure. The app context gives
            # synthesize() its `g`.
            with app.app_context():
                synthesize(warmup_text, engine, TTS_LANGUAGE_DEFAULT, label="warmup")
            metrics.set_warm(engine, True)
            logger.info(f"Warmup OK {engine} ({time.monotonic() - start_time:.2f}s)")
        except Exception as exc:
            metrics.set_warm(engine, False)
            logger.warning(f"Warmup failed for {engine}: {type(exc).__name__}: {exc} - will retry on first request")

    for slot_index in range(size):
        ENGINE_POOL.put(slot_index)
    logger.info(f"Pool ready: {size} slot(s) for engines {TTS_ENGINES}")


class JSONProvider(DefaultJSONProvider):
    """Custom JSON provider — datetime/date as 'YYYY-MM-DD HH:MM:SS'."""

    # Keys keep the order the route builds them in. JSON_SORT_KEYS stopped
    # working in Flask 3.0; the provider attribute works on 2.3 and 3.x alike.
    sort_keys = False

    def default(self, o):
        """Serialize datetime/date values with DATETIME_FMT, delegate the rest."""
        if isinstance(o, datetime | date):
            return o.strftime(DATETIME_FMT)
        return super().default(o)


# No static folder: Flask would otherwise register /static/<path:filename>,
# the one route without @token_required, on the port compose publishes.
app = Flask(__name__, static_folder=None)
app.json = JSONProvider(app)
app.url_map.strict_slashes = False
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_host=1)
app.config.update(
    dict(
        MAX_CONTENT_LENGTH=MAX_CONTENT_LENGTH,
    )
)
CORS(
    app,
    resources={r"/api/*": {"origins": CORS_ORIGINS}, r"/v1/*": {"origins": CORS_ORIGINS}},
    expose_headers=["X-Request-Id"],
)


def get_req_id() -> str:
    """Return the correlation id of the current request, or an empty string outside one."""
    return getattr(g, "request_id", "")


def detect_audio_mime(audio_bytes: bytes) -> tuple[str, str]:
    """Return (mimetype, extension) by sniffing audio bytes header."""
    return audio_mime(audio_bytes), audio_format(audio_bytes)


def parse_tts_payload() -> dict:
    """Read a TTS request from the JSON body, form data or query string.

    Returns:
        The deserialized payload as produced by TtsRequestSchema.

    Raises:
        MarshmallowValidationError: If the payload fails schema validation.
    """
    payload = request.get_json(silent=True) if request.is_json else None
    if not payload:
        payload = request.form.to_dict() or request.args.to_dict()

    schema = TtsRequestSchema()
    errors = schema.validate(payload)
    if errors:
        raise MarshmallowValidationError(errors)
    return schema.load(payload)


def load_voices_query() -> dict:
    """Validate the query string of the voice listings; an empty parameter counts as absent.

    The language is lowercased later by validate_language(), as the synthesis
    path does, so `language=RU` lists the voices /api/tts will accept for it.
    """
    args = {key: value for key, value in request.args.items() if value}
    return VoicesQuerySchema().load(args)


def acquire_slot() -> int | None:
    """Take one engine-pool token, or None when the pool is unlimited.

    Raises:
        queue.Empty: TTS_QUEUE_SIZE requests are already waiting, or no token
            freed up within 120 s (both answered as 503 by handle_pool_busy).
    """
    if TTS_POOL_SIZE <= 0:
        return None
    # A free slot is taken at once: only a request that has to wait needs a
    # wait permit, so TTS_QUEUE_SIZE=0 means "never wait", not "always 503".
    try:
        return ENGINE_POOL.get_nowait()
    except queue.Empty:
        pass
    if not WAIT_QUEUE.acquire(blocking=False):
        raise queue.Empty()
    metrics.wait_begin()
    try:
        return ENGINE_POOL.get(timeout=120)
    finally:
        metrics.wait_end()
        WAIT_QUEUE.release()


def release_slot(slot: int | None) -> None:
    """Return a token taken by acquire_slot to the pool (no-op for None)."""
    if slot is not None:
        ENGINE_POOL.put(slot)


def synthesize(text: str, engine: str, language: str, voice: str | None = None, label: str = "") -> bytes:
    """Run text_to_speech_bytes and log one Synthesis line with the engine time.

    The request line in after_request carries the whole request time, which
    includes the wait for a pool slot. This line measures only the engine call,
    so an operator can tell a slow engine from a request that waited for a slot.
    The exception, if any, is re-raised unchanged for the error handlers.

    Args:
        text: Text to synthesize.
        engine: Engine name to synthesize with.
        language: Two-letter language code passed to the engine.
        voice: Engine-specific voice id, or None for the engine default.
        label: Optional qualifier after "Synthesis", such as "chunk 2/5".

    Returns:
        The audio bytes produced by the engine.
    """
    start_time = time.monotonic()
    size_part = ""
    audio_size: int | None = None
    error_name: str | None = None
    status = "failed"
    # A request whose text, language or engine name failed validation never
    # reached an engine, so it must not become a registry key: the engine name
    # is request input, and one registry entry per unknown name would grow
    # /metrics without bound.
    reached_engine = True
    try:
        audio = text_to_speech_bytes(text=text, engine=engine, language=language, voice=voice)
        audio_size = len(audio)
        size_part = f"bytes={audio_size} "
        status = "ok"
        return audio
    except Exception as exc:
        error_name = type(exc).__name__
        status = f"failed {error_name}"
        reached_engine = not isinstance(exc, ValidationError)
        raise
    finally:
        elapsed_ms = int((time.monotonic() - start_time) * 1000)
        name = f"Synthesis {label}" if label else "Synthesis"
        logger.info(
            f"[{get_req_id()}] {name}: engine={engine} language={language} "
            f"voice={voice} chars={len(text)} {size_part}ms={elapsed_ms} {status}",
            extra={
                "request_id": get_req_id(),
                "event": "synthesis",
                "engine": engine,
                "language": language,
                "voice": voice,
                "chars": len(text),
                "bytes": audio_size,
                "ms": elapsed_ms,
                "ok": status == "ok",
                "error": error_name,
            },
        )
        if reached_engine:
            metrics.record(engine, elapsed_ms, status == "ok", error_name)


def is_openai_path() -> bool:
    """Whether the current request is for the OpenAI-compatible /v1 routes, which answer errors in OpenAI's envelope."""
    return request.path == "/v1" or request.path.startswith("/v1/")


def openai_error(message: str, status: int, param: str | None = None, code: str | None = None):
    """Answer `status` in the OpenAI error envelope, typed server_error for a 5xx and invalid_request_error otherwise."""
    error_type = "server_error" if status >= 500 else "invalid_request_error"
    return jsonify(error_body(message, param, error_type, code)), status


def unauthorized():
    """Answer 401 in the OpenAI envelope under /v1 and as {error, request_id} everywhere else."""
    if is_openai_path():
        return openai_error("Unauthorized", 401, code="invalid_api_key")
    return jsonify({"error": "Unauthorized", "request_id": get_req_id()}), 401


def token_required(view):
    """Require Authorization: Bearer <token> when TTS_TOKENS is non-empty."""

    @wraps(view)
    def wrapper(*args, **kwargs):
        """Reject the request with 401 unless it carries a known bearer token."""
        if not TTS_TOKENS:
            return view(*args, **kwargs)

        header = request.headers.get("Authorization", "")
        scheme, unused_separator, token = header.partition(" ")
        if scheme != "Bearer" or not token:
            logger.warning(f"[{get_req_id()}] Auth missing/invalid scheme: {scheme!r}")
            return unauthorized()

        for known in TTS_TOKENS:
            if hmac.compare_digest(token, known):
                return view(*args, **kwargs)

        logger.warning(f"[{get_req_id()}] Auth invalid token")
        return unauthorized()

    return wrapper


@app.before_request
def assign_request_id():
    """Attach a correlation id (the client's X-Request-Id when well-formed) and a start timestamp."""
    incoming = request.headers.get("X-Request-Id", "")
    g.request_id = incoming if REQUEST_ID_RE.match(incoming) else uuid.uuid4().hex[:12]
    g.start_time = time.monotonic()


def body_limit() -> int:
    """Return the body cap in bytes of the current route: the sample cap for the upload, the JSON cap elsewhere."""
    return TTS_MAX_SAMPLE_BYTES if request.endpoint == SAMPLE_UPLOAD_ENDPOINT else TTS_MAX_BODY_BYTES


@app.before_request
def check_body_size():
    """Answer 413 before the body is read when its declared length is over the cap of the route.

    A body without Content-Length is never read by Werkzeug behind the WSGI
    bridge, which does not mark its input as terminated, so the header is all
    there is to check.
    """
    if request.content_length is not None and request.content_length > body_limit():
        abort(413)


@app.after_request
def after_request(resp):
    """Log the request line with its status and duration, echo the request id, then return the response."""
    log_fn = logger.debug if request.path in QUIET_PATHS else logger.info
    elapsed = time.monotonic() - getattr(g, "start_time", time.monotonic())
    log_fn(
        f"[{get_req_id()}] {request.method} {request.path}: {resp.status} ({elapsed:.3f}s)",
        extra={
            "request_id": get_req_id(),
            "method": request.method,
            "path": request.path,
            "status": resp.status_code,
            "ms": int(elapsed * 1000),
        },
    )
    resp.headers["X-Request-Id"] = get_req_id()
    return resp


@app.route("/api/health", methods=["GET"])
def health():
    """Report liveness plus the configured engines and free pool slots."""
    return (
        jsonify(
            {
                "status": "ok",
                # Whether requests need a bearer token: the web UI reads this
                # before deciding to show its sign-in screen.
                "auth": bool(TTS_TOKENS),
                "engine": TTS_ENGINE_DEFAULT,
                "engines": TTS_ENGINES,
                "pool_size": TTS_POOL_SIZE,
                "queue_size": TTS_QUEUE_SIZE,
                "available": ENGINE_POOL.qsize(),
            }
        ),
        200,
    )


def metrics_snapshot() -> dict:
    """Return the registry snapshot with this server's pool numbers and the installed engines."""
    return metrics.snapshot(
        pool_size=TTS_POOL_SIZE,
        pool_available=ENGINE_POOL.qsize(),
        queue_size=TTS_QUEUE_SIZE,
        available=get_available_engines().keys(),
    )


@app.route("/api/metrics", methods=["GET"])
@token_required
def metrics_json():
    """Uptime, pool occupancy and per-engine call counts, failures and latency percentiles as JSON."""
    return jsonify(metrics_snapshot()), 200


@app.route("/metrics", methods=["GET"])
@token_required
def metrics_prometheus():
    """The same numbers in the Prometheus exposition format, for a scraper sending the bearer token."""
    return Response(metrics.prometheus_text(metrics_snapshot()), content_type=metrics.PROMETHEUS_CONTENT_TYPE)


@app.route("/api/engines", methods=["GET"])
@token_required
def engines_list():
    """List supported engines alongside the ones installed and preloaded here."""
    available = sorted(get_available_engines().keys())
    return (
        jsonify(
            {
                "supported": get_supported_engines(),
                "available": available,
                "preload": TTS_ENGINES,
                "default": TTS_ENGINE_DEFAULT,
                "language": TTS_LANGUAGE_DEFAULT,
            }
        ),
        200,
    )


@app.route("/api/models", methods=["GET"])
@token_required
def models_list():
    """List every engine with its install status and on-disk models, one row per model."""
    rows = collect_engine_rows()
    return jsonify({"models": [{"engine": engine, "status": status, "model": model} for engine, status, model in rows]}), 200


@app.route("/api/voices", methods=["GET"])
@token_required
def voices_list():
    """List selectable voices for an engine + language (e.g. Silero ru speakers)."""
    query = load_voices_query()
    engine = query["engine"] or TTS_ENGINE_DEFAULT
    language = validate_language(query["language"] or TTS_LANGUAGE_DEFAULT)
    info = get_engine_voices(engine, language)
    # Only the sample-cloning engine has files behind its voices; the web UI
    # shows their size, rate and length in the samples table.
    samples = describe_sample_files() if engine == "coquitts" else []
    return (
        jsonify(
            {
                "engine": engine,
                "language": language,
                "voices": info.get("voices", []),
                "default": info.get("default"),
                # Whether the engine blends voices ("af_bella(2)+af_sky(1)"); the
                # Studio offers free text instead of a select when it does.
                "mix": bool(info.get("mix")),
                "samples": samples,
            }
        ),
        200,
    )


def read_wav_info(audio_bytes: bytes) -> tuple[int, int, float]:
    """Return (rate, channels, seconds) of a PCM WAV.

    Raises:
        ValidationError: The bytes are not a PCM WAV that the stdlib `wave` module can open.
    """
    try:
        with wave.open(io.BytesIO(audio_bytes), "rb") as wav_file:
            rate = wav_file.getframerate()
            channels = wav_file.getnchannels()
            seconds = round(wav_file.getnframes() / rate, 2) if rate > 0 else 0.0
    except (wave.Error, EOFError) as exc:
        raise ValidationError(f"Upload is not a PCM WAV: {type(exc).__name__}: {exc}") from exc
    return rate, channels, seconds


@app.route("/api/voices", methods=["POST"])
@token_required
def voices_upload():
    """Store an uploaded PCM WAV as a new coquitts voice sample (multipart: file, name, engine)."""
    form = VoiceUploadSchema().load(request.form.to_dict())
    upload = request.files.get("file")
    if upload is None:
        raise ValidationError("Missing multipart field 'file'")
    audio_bytes = upload.read()
    # MAX_CONTENT_LENGTH is the larger of the two body caps, so the sample cap is checked here.
    if len(audio_bytes) > TTS_MAX_SAMPLE_BYTES:
        abort(413)
    rate, channels, seconds = read_wav_info(audio_bytes)

    target = sample_path_for_voice(form["name"])
    if os.path.exists(target):
        logger.warning(f"[{get_req_id()}] Voice '{form['name']}' already exists: {target}")
        raise ValidationError(f"Voice '{form['name']}' already exists")
    if len(list_sample_files()) >= TTS_MAX_SAMPLES:
        raise ValidationError(f"Sample limit reached ({TTS_MAX_SAMPLES}); delete one first")
    os.makedirs(get_samples_dir(), exist_ok=True)
    # Written through a .tmp neighbour so a half-written sample never shows up in list_voices().
    history.write_atomic(target, audio_bytes)

    logger.info(f"[{get_req_id()}] Voice '{form['name']}' saved: {len(audio_bytes)} bytes {rate} Hz {channels} ch {seconds}s")
    return (
        jsonify(
            {
                "engine": form["engine"],
                "voice": form["name"],
                "bytes": len(audio_bytes),
                "rate": rate,
                "channels": channels,
                "seconds": seconds,
            }
        ),
        201,
    )


@app.route("/api/voices/<name>", methods=["DELETE"])
@token_required
def voices_delete(name: str):
    """Remove a coquitts voice sample and its qwentts transcript, the COQUITTS_SAMPLE default included.

    Deleting the default is allowed on purpose: a request without `voice` then
    fails with the engine's voice_sample_missing message, which names the file
    to record, and the web UI warns before the click.
    """
    form = VoiceUploadSchema().load({"name": name, "engine": request.args.get("engine")})
    target = sample_path_for_voice(form["name"])
    if not os.path.isfile(target):
        abort(404)
    os.remove(target)
    # The qwentts transcript goes with its sample: a WAV recorded later under the
    # same name would otherwise be cloned against words it does not say.
    safe_unlink(os.path.splitext(target)[0] + ".txt")
    logger.info(f"[{get_req_id()}] Voice '{form['name']}' deleted: {target}")
    return jsonify({"result": True}), 200


@app.route("/api/voices/<name>/audio", methods=["GET"])
@token_required
def voices_audio(name: str):
    """Serve a coquitts voice sample WAV inline, or as a download when ?download is truthy."""
    form = VoiceUploadSchema().load({"name": name, "engine": request.args.get("engine")})
    target = sample_path_for_voice(form["name"])
    if not os.path.isfile(target):
        abort(404)
    download = request.args.get("download", "").lower() in TRUE_VALUES
    return send_file(
        target,
        mimetype="audio/wav",
        as_attachment=download,
        download_name=f"{form['name']}.wav",
    )


def stream_tts(text: str, engine: str, language: str, voice: str | None = None):
    """Synthesize per chunk and stream audio as it is ready (chunked transfer).

    WAV engines emit one streaming WAV (single header + concatenated PCM); MP3
    (gtts) concatenates per-chunk bytes. One pool slot is held for the whole
    stream and released when the generator ends or the response is closed.
    Behind watch_disconnects() the stream stops before the next chunk once the
    client has gone, so nobody holds a slot to synthesize audio nobody hears.

    Args:
        text: Full utterance; split into chunks of TTS_STREAM_MAX_CHARS.
        engine: Engine name to synthesize with.
        language: Two-letter language code passed to the engine.
        voice: Engine-specific voice id, or None for the engine default.

    Returns:
        A streaming Response (a busy pool raises queue.Empty, answered as 503).
    """
    chunks = chunk_text(text, max_len=TTS_STREAM_MAX_CHARS) or [text]
    slot = acquire_slot()

    # Synthesize the first chunk up front so the audio format (and any engine
    # error) is known before the streaming response headers are committed.
    try:
        first = synthesize(text=chunks[0], engine=engine, language=language, voice=voice, label=f"chunk 1/{len(chunks)}")
    except Exception:
        release_slot(slot)
        raise

    mimetype, unused_ext = detect_audio_mime(first)
    is_wav = mimetype == "audio/wav"
    held_slots = [slot]
    # None outside watch_disconnects() (the debug server, the test client).
    disconnected = DISCONNECT_EVENTS.get(request.headers.get(DISCONNECT_HEADER, ""))

    def release_held_slot() -> None:
        """Give the slot back once, whichever comes first: the end of the stream or the response close."""
        try:
            release_slot(held_slots.pop())
        except IndexError:
            pass

    def generate():
        """Yield the first chunk, then each remaining chunk as it is synthesized."""
        try:
            if is_wav:
                rate, channels, width = wav_params(first)
                yield streaming_wav_header(rate, channels, width)
                yield wav_data(first)
            else:
                yield first
            for index, chunk in enumerate(chunks[1:], start=2):
                if disconnected is not None and disconnected.is_set():
                    logger.info(f"[{get_req_id()}] Stream stopped: client gone before chunk {index}/{len(chunks)}")
                    return
                blob = synthesize(
                    text=chunk, engine=engine, language=language, voice=voice, label=f"chunk {index}/{len(chunks)}"
                )
                yield wav_data(blob) if is_wav else blob
        except Exception as exc:
            logger.error(f"[{get_req_id()}] stream aborted: {type(exc).__name__}: {exc}\n{traceback.format_exc()}")
        finally:
            release_held_slot()

    response = Response(stream_with_context(generate()), mimetype=mimetype)
    # A HEAD request, or a client gone before the first chunk, closes the
    # response without ever starting generate(), so its finally never runs.
    response.call_on_close(release_held_slot)
    return response


@app.route("/api/tts", methods=["GET", "POST"])
@token_required
def tts_generate():
    """Synthesize the requested text and return it as a stream or a file download."""
    data = parse_tts_payload()
    text = data["text"]
    engine = data.get("engine") or TTS_ENGINE_DEFAULT
    language = data.get("language") or TTS_LANGUAGE_DEFAULT
    voice = data.get("voice")

    logger.info(
        f"[{get_req_id()}] TTS request: engine={engine} language={language} "
        f"voice={voice} chars={len(text)} stream={data['stream']}"
    )

    if data["stream"]:
        return stream_tts(text, engine, language, voice)

    slot = acquire_slot()
    try:
        audio_bytes = synthesize(text=text, engine=engine, language=language, voice=voice)
    finally:
        release_slot(slot)

    mimetype, ext = detect_audio_mime(audio_bytes)
    timestamp = datetime.now(TIMEZONE).strftime("%Y%m%d_%H%M%S")
    return send_file(
        io.BytesIO(audio_bytes),
        mimetype=mimetype,
        as_attachment=True,
        download_name=f"tts_{timestamp}.{ext}",
    )


@app.route("/api/history", methods=["POST"])
@token_required
def history_create():
    """Synthesize the text in one piece, store it in the history and return the item."""
    data = HistoryCreateSchema().load(request.get_json(silent=True) or {})
    text = data["text"]
    engine = data.get("engine") or TTS_ENGINE_DEFAULT
    language = data.get("language") or TTS_LANGUAGE_DEFAULT
    voice = data.get("voice")
    logger.info(f"[{get_req_id()}] History request: engine={engine} language={language} voice={voice} chars={len(text)}")

    slot = acquire_slot()
    start_time = time.monotonic()
    try:
        audio_bytes = synthesize(text=text, engine=engine, language=language, voice=voice)
    finally:
        release_slot(slot)
    elapsed = time.monotonic() - start_time

    meta = {"engine": engine, "language": language, "voice": voice, "text": text, "elapsed": elapsed}
    item = history.save_item(TTS_HISTORY_DIR, audio_bytes, meta, datetime.now(TIMEZONE), TTS_HISTORY_MAX)
    return jsonify(item), 201


@app.route("/api/history", methods=["GET"])
@token_required
def history_list():
    """Page through the history newest first, with `text` cut to a preview."""
    query = HistoryListSchema().load(request.args.to_dict())
    total, items = history.list_items(TTS_HISTORY_DIR, query["limit"], query["offset"])
    return jsonify({"total": total, "items": items}), 200


@app.route("/api/history/<item_id>", methods=["GET"])
@token_required
def history_get(item_id: str):
    """Return one history item with its full text, or 404."""
    item = history.get_item(TTS_HISTORY_DIR, item_id)
    if item is None:
        abort(404)
    return jsonify(item), 200


@app.route("/api/history/<item_id>/audio", methods=["GET"])
@token_required
def history_audio(item_id: str):
    """Serve the stored audio inline, or as a download when ?download is truthy."""
    path = history.audio_path(TTS_HISTORY_DIR, item_id)
    if path is None:
        abort(404)
    fmt = path.rsplit(".", 1)[-1]
    mimetype = {"wav": "audio/wav", "mp3": "audio/mpeg"}.get(fmt, "application/octet-stream")
    download = request.args.get("download", "").lower() in TRUE_VALUES
    # send_file resolves a relative path against the Flask root, not the cwd.
    return send_file(
        os.path.abspath(path),
        mimetype=mimetype,
        as_attachment=download,
        download_name=f"tts_{item_id}.{fmt}",
    )


@app.route("/api/history/<item_id>", methods=["DELETE"])
@token_required
def history_delete(item_id: str):
    """Remove one history item (audio plus sidecar), or 404."""
    if not history.delete_item(TTS_HISTORY_DIR, item_id):
        abort(404)
    return jsonify({"result": True}), 200


@app.route("/v1/audio/speech", methods=["POST"])
@token_required
def openai_speech():
    """Synthesize `input` the way OpenAI's POST /v1/audio/speech does and return the audio body."""
    data = SpeechRequestSchema().load(request.get_json(silent=True) or {})
    engine = map_model_name(data["model"], TTS_ENGINE_DEFAULT)
    if engine not in get_available_engines():
        raise OpenAIRequestError(f"Model '{data['model']}' is not an installed engine", param="model")
    text = data["input"]
    voice = map_voice_name(data["voice"])
    language = data["language"] or TTS_LANGUAGE_DEFAULT
    response_format = data["response_format"]
    speed = data["speed"]
    logger.info(
        f"[{get_req_id()}] OpenAI speech: engine={engine} language={language} "
        f"voice={voice} chars={len(text)} format={response_format} speed={speed}"
    )

    slot = acquire_slot()
    try:
        audio_bytes = synthesize(text=text, engine=engine, language=language, voice=voice)
    finally:
        release_slot(slot)

    unused_mime, native_format = detect_audio_mime(audio_bytes)
    body, mimetype = prepare_audio(audio_bytes, native_format, response_format, speed)
    return Response(body, mimetype=mimetype)


@app.route("/v1/models", methods=["GET"])
@token_required
def openai_models():
    """List the installed engines as OpenAI models, plus `tts-1` for clients that default to it."""
    names = sorted(get_available_engines().keys()) + ["tts-1"]
    data = [{"id": name, "object": "model", "created": 0, "owned_by": "text-to-speech"} for name in names]
    return jsonify({"object": "list", "data": data}), 200


@app.route("/v1/audio/voices", methods=["GET"])
@token_required
def openai_voices():
    """List the voices of the engine behind ?model= (default engine when omitted), as {"voices": [...]}."""
    query = load_voices_query()
    engine = map_model_name(query["model"], TTS_ENGINE_DEFAULT)
    language = validate_language(query["language"] or TTS_LANGUAGE_DEFAULT)
    info = get_engine_voices(engine, language)
    return jsonify({"voices": info.get("voices", [])}), 200


# Every handler below answers a /v1 path in the OpenAI envelope with the same
# status, because that envelope is the only error shape OpenAI clients parse.
@app.errorhandler(OpenAIRequestError)
def handle_openai_request_error(error):
    """Answer a request a /v1 route refused with the OpenAI fields and the status it carries."""
    logger.warning(f"[{get_req_id()}] {type(error).__name__}: {error.message}")
    return jsonify(error_body(error.message, error.param, error.error_type)), error.status


@app.errorhandler(queue.Empty)
def handle_pool_busy(error):
    """Answer 503 when acquire_slot found the wait queue full or waited out its timeout."""
    logger.warning(f"[{get_req_id()}] All engine slots busy")
    if is_openai_path():
        return openai_error("All engine slots busy", 503)
    return jsonify({"error": "All engine slots busy"}), 503


@app.errorhandler(MarshmallowValidationError)
def handle_marshmallow_validation_error(error):
    """Answer 400 when the request payload fails schema validation.

    The first failing field travels as `message` ("text: Missing data for
    required field."), so a client sees why without the server log.
    """
    logger.warning(f"[{get_req_id()}] Validation error: {error.messages}")
    body = validation_error_body(error.messages)
    if is_openai_path():
        return jsonify(body), 400
    return jsonify({"error": "Bad Request", "message": body["error"]["message"], "request_id": get_req_id()}), 400


@app.errorhandler(ValidationError)
def handle_tts_validation_error(error):
    """Answer 400 when the TTS layer rejects the text, language, voice or upload.

    The reason travels as `message`: the web UI shows it beside the control the
    operator just used (a duplicate voice name, a file that is not a WAV), where
    a bare "Bad Request" would read as a button that did nothing. These messages
    are written without filesystem paths, unlike the ones logged.
    """
    logger.warning(f"[{get_req_id()}] {type(error).__name__}: {str(error)}")
    if is_openai_path():
        return openai_error(str(error), 400)
    return jsonify({"error": "Bad Request", "message": str(error), "request_id": get_req_id()}), 400


@app.errorhandler(EngineNotAvailableError)
def handle_engine_not_available(error):
    """Answer 503 when the requested engine has no usable installation."""
    logger.warning(f"[{get_req_id()}] {type(error).__name__}: {str(error)}")
    if is_openai_path():
        return openai_error("Service Unavailable", 503)
    return jsonify({"error": "Service Unavailable", "request_id": get_req_id()}), 503


@app.errorhandler(CustomError)
def handle_custom_error(error):
    """Return the engine-supplied error payload verbatim with its own status."""
    # Engine produced a structured payload — return it verbatim, log a one-liner.
    body = dict(error.payload)
    body.setdefault("request_id", get_req_id())
    summary = (body.get("message") or body.get("error") or "").splitlines()[0][:200]
    logger.warning(f"[{get_req_id()}] CustomError ({body.get('error')}): {summary}")
    if is_openai_path():
        # The engine's error name (voice_sample_missing) is the machine-readable part, so it becomes `code`.
        return openai_error(body.get("message") or body.get("error") or "TTS failed", error.status, code=body.get("error"))
    return jsonify(body), error.status


@app.errorhandler(TTSException)
def handle_tts_exception(error):
    """Answer 500 for any synthesis failure not covered by a narrower handler."""
    logger.error(f"[{get_req_id()}] {type(error).__name__}: {str(error)}\n{traceback.format_exc()}")
    if is_openai_path():
        return openai_error("TTS failed", 500)
    return jsonify({"error": "TTS failed", "request_id": get_req_id()}), 500


@app.errorhandler(413)
def payload_too_large(error):
    """Answer 413 when the body exceeds the cap of its route, echoing the limit."""
    limit_mb = body_limit() // (1024 * 1024)
    logger.warning(f"[{get_req_id()}] Payload too large (limit={limit_mb}MB)")
    if is_openai_path():
        return openai_error(f"Payload Too Large (limit {limit_mb} MB)", 413)
    return (
        jsonify(
            {
                "error": "Payload Too Large",
                "limit_mb": limit_mb,
                "request_id": get_req_id(),
            }
        ),
        413,
    )


@app.errorhandler(Exception)
def handle_exception(exc):
    """Map any unhandled exception to its HTTP status, or to 500 with a traceback."""
    if isinstance(exc, werkzeug.exceptions.HTTPException):
        logger.warning(f"[{get_req_id()}] HTTP {exc.code} {exc.name}")
        if is_openai_path():
            return openai_error(exc.name, exc.code)
        return jsonify({"error": exc.name, "request_id": get_req_id()}), exc.code
    logger.error(f"[{get_req_id()}] {type(exc).__name__}: {str(exc)}\n{traceback.format_exc()}")
    if is_openai_path():
        return openai_error("Internal Server Error", 500)
    return jsonify({"error": "Internal Server Error", "request_id": get_req_id()}), 500


def close_wsgi_responses(wsgi_app):
    """Wrap a WSGI app so every response iterable gets its close() call.

    uvicorn's WSGI bridge iterates the response and drops it without calling
    close(), which is what releases the file behind a send_file response. CPython
    closes it on the next garbage collection anyway, but the WSGI contract says
    close() is called, and the streaming generator's finally block, which
    returns its pool slot, runs when its response is closed.
    """

    def wrapper(environ, start_response):
        """Yield the wrapped app's response and close it afterwards, whatever happened."""
        response = wsgi_app(environ, start_response)
        try:
            yield from response
        finally:
            close = getattr(response, "close", None)
            if close is not None:
                close()

    return wrapper


def watch_disconnects(asgi_app):
    """Wrap an ASGI app so the WSGI request behind it learns when its client has gone.

    uvicorn's WSGI bridge reads the request body and never calls receive()
    again, so it never hears http.disconnect, and a stream keeps synthesizing
    every chunk for nobody while it holds a pool slot. This wrapper reads the
    body itself and replays it to the bridge, then keeps listening on the real
    channel: http.disconnect sets a threading.Event that stream_tts checks
    before each chunk. The Event is registered in DISCONNECT_EVENTS under a
    fresh id sent to the app in DISCONNECT_HEADER; any copy of that header the
    client sent is dropped, so a client cannot name another request's Event.
    """
    header_name = DISCONNECT_HEADER.lower().encode("latin1")

    async def wrapper(scope, receive, send):
        """Serve one scope; anything but HTTP (the lifespan scope) passes through untouched."""
        if scope["type"] != "http":
            await asgi_app(scope, receive, send)
            return
        # The whole body, as the bridge would have read it before calling the app.
        messages = []
        while True:
            message = await receive()
            messages.append(message)
            if message["type"] != "http.request" or not message.get("more_body", False):
                break
        gone_already = messages[-1]["type"] == "http.disconnect"
        request_key = uuid.uuid4().hex
        disconnected = threading.Event()
        gone = asyncio.Event()
        DISCONNECT_EVENTS[request_key] = disconnected
        headers = [(name, value) for name, value in scope.get("headers", []) if name.lower() != header_name]
        headers.append((header_name, request_key.encode("latin1")))

        async def replay():
            """Hand the bridge the buffered body, then the disconnect once it has happened."""
            if messages:
                return messages.pop(0)
            await gone.wait()
            return {"type": "http.disconnect"}

        async def listen():
            """Wait for http.disconnect on the real channel and flag it for the WSGI thread."""
            if not gone_already:
                while (await receive())["type"] != "http.disconnect":
                    pass
            disconnected.set()
            gone.set()

        listener = asyncio.ensure_future(listen())
        try:
            await asgi_app(dict(scope, headers=headers), replay, send)
        finally:
            listener.cancel()
            await asyncio.gather(listener, return_exceptions=True)
            DISCONNECT_EVENTS.pop(request_key, None)

    return wrapper


def main() -> int:
    """Warm the engine pool and serve the app via Flask (debug) or uvicorn.

    Returns:
        The process exit code (0 once the server loop ends).
    """
    logger.info(
        f"Starting TTS server on {TTS_HOST}:{TTS_PORT} "
        f"debug={TTS_DEBUG} engines={TTS_ENGINES} default={TTS_ENGINE_DEFAULT} pool={TTS_POOL_SIZE} "
        f"queue={TTS_QUEUE_SIZE} "
        f"auth={'on' if TTS_TOKENS else 'off'}"
    )
    if not TTS_TOKENS:
        logger.warning("Auth is off: TTS_TOKENS is empty, so every route answers without a token")
    # The debug reloader runs this module twice: a parent that only watches the
    # files and a child (WERKZEUG_RUN_MAIN=true) that serves. Only the child
    # warms the engines, or every model would load twice.
    if not TTS_DEBUG or os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        init_engine_pool()
    if TTS_DEBUG:
        app.run(host=TTS_HOST, port=TTS_PORT, debug=True)
    else:
        # Imported lazily: uvicorn is only needed for production serving, so a
        # debug-only install does not have to provide it.
        import uvicorn

        # uvicorn's own WSGI bridge, not asgiref's WsgiToAsgi. asgiref ran every
        # WSGI call on one shared thread, so a synthesis blocked /api/health and
        # TTS_POOL_SIZE above 1 never meant anything, and its deadlock guard is a
        # contextvar that a keep-alive connection can carry into the next
        # request: that request then died with "Single thread executor already
        # being used, would deadlock" before Flask saw it, answered as a
        # plain-text 500. uvicorn's bridge runs requests on a thread pool and
        # has no such guard. It is built here rather than through
        # interface="wsgi" because that spelling fixes the pool at 10 threads:
        # the synthesis requests allowed in (running plus waiting, see
        # acquire_slot) get their own threads and LIGHT_THREADS stay free for
        # the rest, so /api/health answers during a burst. uvicorn warns that
        # this bridge is deprecated in favour of a2wsgi; the warning is silenced
        # rather than adding a dependency to the image for the same behaviour.
        warnings.filterwarnings("ignore", message="Uvicorn's native WSGI implementation is deprecated")
        from uvicorn.middleware.wsgi import WSGIMiddleware

        threads = max(TTS_POOL_SIZE, 1) + TTS_QUEUE_SIZE + LIGHT_THREADS
        uvicorn.run(
            watch_disconnects(WSGIMiddleware(close_wsgi_responses(app), workers=threads)),
            host=TTS_HOST,
            port=TTS_PORT,
            log_config=None,  # always None: keep our LOGGING, never run uvicorn's own dictConfig
            access_log=False,  # after_request logs every request line; only QUIET_PATHS are demoted to debug
            # send_file responses already carry a Date header from Werkzeug; uvicorn's
            # own copy made every audio fetch a duplicate-header warning in nginx.
            date_header=False,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
