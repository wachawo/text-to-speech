#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Qwen3-TTS engine: nine preset speakers and voice cloning from the shared samples.

A preset speaker (`serena`, `ryan`, ...) is spoken by the CustomVoice checkpoint
(QWENTTS_MODEL); any other voice names a sample WAV in the samples directory
(the one coquitts clones from) and is cloned by the Base checkpoint
(QWENTTS_CLONE_MODEL). A `<name>.txt` transcript next to the sample enables the
in-context cloning mode; without one only the speaker embedding is used.

See: https://github.com/QwenLM/Qwen3-TTS (Apache-2.0)
"""

import io
import logging
import os
import threading

# numpy is a base dependency of the package, so it needs no guard.
import numpy as np

# Local imports
from libs.cached_loader import load_cached
from libs.cli import chunk_text
from libs.exceptions import EngineNotAvailableError, TTSException, ValidationError
from libs.models import models_directory, qwentts_checkpoint_complete
from libs.sample_resolver import list_sample_files, sample_path_for_voice

logger = logging.getLogger(__name__)

# The engine splits the text itself, so a long text is many short model calls;
# the bound keeps one request from holding the concatenated audio of hours.
MAX_TEXT_LENGTH = 50_000
# Characters per model call. Short calls keep the cloned voice from drifting
# in pace and bound the cost of a chunk that never reaches its end token.
CHUNK_CHARS = 300
# Codec frames per call, 12.5 per second: about 164 s, far past one chunk.
MAX_NEW_TOKENS = 2048

DEFAULT_QWENTTS_MODEL = "Qwen3-TTS-12Hz-1.7B-CustomVoice"
DEFAULT_QWENTTS_CLONE_MODEL = "Qwen3-TTS-12Hz-0.6B-Base"
DEFAULT_QWENTTS_VOICE = "serena"
HF_ORGANIZATION = "Qwen"

# The preset speakers of the CustomVoice checkpoints (0.6B and 1.7B share them),
# as model.get_supported_speakers() reports them. Kept here so listing voices
# loads no model.
PRESET_SPEAKERS = ("aiden", "dylan", "eric", "ono_anna", "ryan", "serena", "sohee", "uncle_fu", "vivian")

# 2-char language code -> the language name the Qwen3-TTS API takes.
LANGUAGE_NAMES = {
    "en": "English",
    "zh": "Chinese",
    "ja": "Japanese",
    "ko": "Korean",
    "de": "German",
    "fr": "French",
    "ru": "Russian",
    "pt": "Portuguese",
    "es": "Spanish",
    "it": "Italian",
}

# Cache (checkpoint, device, dtype) -> Qwen3TTSModel. The CustomVoice and the
# Base checkpoint are separate entries; each takes 15-40 s to load.
QWEN_CACHE: dict = {}
# Guards the first load only, so concurrent first requests load a checkpoint once.
QWEN_CACHE_LOCK = threading.Lock()
# Concurrent calls on one model contend instead of running in parallel
# (upstream issue 350), so synthesis runs one request at a time.
INFERENCE_LOCK = threading.Lock()

# torch, qwen-tts and soundfile are optional: without any of them the module
# still imports with AVAILABLE=False, the engine-plugin contract.
try:
    import soundfile  # type: ignore
    import torch
    from qwen_tts import Qwen3TTSModel  # type: ignore

    AVAILABLE = True
except ImportError:
    AVAILABLE = False
    logger.warning("Qwen3-TTS not available. Install with: ttsgen --install qwentts")


def is_available() -> bool:
    """Report whether torch, qwen-tts and soundfile are installed."""
    return AVAILABLE


def get_models_directory() -> str:
    """Resolve the directory holding the Qwen3-TTS checkpoints.

    Returns:
        QWENTTS_MODELS when set (a relative value is anchored on the project
        root, not the cwd), else `cache/qwentts` in the project root.
    """
    return models_directory("qwentts")


def ensure_checkpoint(name: str, local_dir: str) -> None:
    """Download the `Qwen/<name>` snapshot into local_dir unless a complete one is there.

    The same call the installer makes, so the engine always loads from
    `<models dir>/<name>` and nothing lands in the Hugging Face cache of the
    home directory. A partial directory is completed, not replaced.

    Raises:
        TTSException: The download failed or left the snapshot incomplete.
    """
    if qwentts_checkpoint_complete(local_dir):
        return
    hint = "run `ttsgen --install qwentts`"
    try:
        # Late import: huggingface_hub arrives with transformers, and only a missing checkpoint needs it.
        from huggingface_hub import snapshot_download

        logger.info(f"Downloading {HF_ORGANIZATION}/{name} into {local_dir}")
        snapshot_download(repo_id=f"{HF_ORGANIZATION}/{name}", local_dir=local_dir)
    except Exception as exc:
        raise TTSException(
            f"Qwen3-TTS checkpoint {name} could not be downloaded ({type(exc).__name__}: {exc}); {hint}"
        ) from exc
    if not qwentts_checkpoint_complete(local_dir):
        raise TTSException(f"Qwen3-TTS checkpoint {name} is incomplete; {hint}")


def device_settings() -> tuple[str, object]:
    """Return the device map and dtype: QWENTTS_DEVICE, else cuda when available, else cpu.

    bfloat16 on a GPU; float32 on the CPU, where bfloat16 is slow on many hosts.
    """
    device = os.environ.get("QWENTTS_DEVICE", "").strip() or ("cuda" if torch.cuda.is_available() else "cpu")
    if device == "cuda":
        device = "cuda:0"
    dtype = torch.bfloat16 if device.startswith("cuda") else torch.float32
    return device, dtype


def get_model(name: str):
    """Return the cached Qwen3TTSModel for a checkpoint on this device, loading it lazily.

    A checkpoint missing from `<models dir>/<name>` is downloaded there first,
    under QWEN_CACHE_LOCK, so concurrent first requests download it once.
    """
    local_dir = os.path.join(get_models_directory(), name)
    device, dtype = device_settings()

    def load_model():
        """Download the checkpoint when needed, then load it onto the device."""
        ensure_checkpoint(name, local_dir)
        logger.info(f"Loading Qwen3-TTS {local_dir} on {device} ({dtype})")
        return Qwen3TTSModel.from_pretrained(local_dir, device_map=device, dtype=dtype)

    return load_cached(QWEN_CACHE, QWEN_CACHE_LOCK, (local_dir, device, dtype), load_model)


def checkpoint_for(kind: str) -> str:
    """Return the checkpoint name for a voice kind: QWENTTS_MODEL for a speaker, QWENTTS_CLONE_MODEL for a sample."""
    if kind == "speaker":
        return os.environ.get("QWENTTS_MODEL", "").strip() or DEFAULT_QWENTTS_MODEL
    return os.environ.get("QWENTTS_CLONE_MODEL", "").strip() or DEFAULT_QWENTTS_CLONE_MODEL


def env_voice() -> str:
    """Return QWENTTS_VOICE, the voice for requests that name none, or ''."""
    return os.environ.get("QWENTTS_VOICE", "").strip()


def language_name(language: str) -> str:
    """Map a 2-char language code to its Qwen3-TTS name.

    Raises:
        ValidationError: Qwen3-TTS does not speak the language.
    """
    name = LANGUAGE_NAMES.get(language)
    if name is None:
        raise ValidationError(f"Language '{language}' is not supported by qwentts")
    return name


def read_transcript(sample_wav: str) -> str | None:
    """Return the transcript in `<sample>.txt` next to the sample WAV, or None when there is none."""
    transcript_path = os.path.splitext(sample_wav)[0] + ".txt"
    if not os.path.isfile(transcript_path):
        return None
    with open(transcript_path, encoding="utf-8") as transcript_file:
        transcript = transcript_file.read().strip()
    return transcript or None


def resolve_voice(voice: str) -> tuple[str, str]:
    """Classify a voice as a preset speaker or a sample to clone.

    Returns:
        ("speaker", <lowercase speaker>) or ("sample", <sample WAV path>).

    Raises:
        ValidationError: The voice is neither a preset speaker nor an existing
            sample; the message carries no path.
    """
    if voice.lower() in PRESET_SPEAKERS:
        return "speaker", voice.lower()
    sample_wav = sample_path_for_voice(voice)
    if not os.path.isfile(sample_wav):
        raise ValidationError(f"Unknown voice '{voice}' for qwentts")
    return "sample", sample_wav


def resolve_requested_voice(config: dict) -> tuple[str, str]:
    """Resolve the voice of a request: config['voice'], else QWENTTS_VOICE, else the default speaker.

    An unknown voice the client sent is the client's error (ValidationError);
    an unknown QWENTTS_VOICE is a server misconfiguration (TTSException).
    """
    requested = (config.get("voice") or "").strip()
    if requested:
        return resolve_voice(requested)
    configured = env_voice()
    if not configured:
        return resolve_voice(DEFAULT_QWENTTS_VOICE)
    try:
        return resolve_voice(configured)
    except ValidationError as exc:
        raise TTSException(f"QWENTTS_VOICE is invalid: {exc}") from exc


def synthesize_chunks(model, kind: str, target: str, chunks: list[str], language: str) -> tuple[np.ndarray, int]:
    """Synthesize every chunk with the loaded checkpoint and concatenate the samples.

    Args:
        model: The Qwen3TTSModel that checkpoint_for(kind) names.
        kind: "speaker" or "sample", as resolve_voice returned it.
        target: The preset speaker name or the sample WAV path.
        chunks: Non-empty text chunks in order.
        language: Qwen3-TTS language name.

    Returns:
        (float32 mono samples, sample rate).
    """
    pieces = []
    sample_rate = 24000
    if kind == "speaker":
        with INFERENCE_LOCK:
            for chunk in chunks:
                wavs, sample_rate = model.generate_custom_voice(
                    text=chunk,
                    speaker=target,
                    language=language,
                    non_streaming_mode=True,
                    max_new_tokens=MAX_NEW_TOKENS,
                )
                pieces.append(np.asarray(wavs[0], dtype=np.float32))
    else:
        transcript = read_transcript(target)
        with INFERENCE_LOCK:
            # Built once: generate_voice_clone would otherwise reload, resample
            # and encode the same reference for every chunk.
            prompt = model.create_voice_clone_prompt(
                ref_audio=target,
                ref_text=transcript,
                x_vector_only_mode=transcript is None,
            )
            for chunk in chunks:
                wavs, sample_rate = model.generate_voice_clone(
                    text=chunk,
                    language=language,
                    voice_clone_prompt=prompt,
                    non_streaming_mode=True,
                    max_new_tokens=MAX_NEW_TOKENS,
                )
                pieces.append(np.asarray(wavs[0], dtype=np.float32))
    return np.concatenate(pieces), int(sample_rate)


def samples_to_wav_bytes(samples: np.ndarray, sample_rate: int) -> bytes:
    """Encode float samples as 16-bit PCM WAV bytes, in memory."""
    buffer = io.BytesIO()
    soundfile.write(buffer, samples, sample_rate, format="WAV", subtype="PCM_16")
    return buffer.getvalue()


def generate(text: str, config: dict) -> bytes:
    """Synthesize text with a preset speaker or a cloned sample.

    Args:
        text: Text to synthesize.
        config: Configuration dict with 'language' (2-char code) and optional
            'voice': a preset speaker (case-insensitive) or a sample name under
            the samples directory. Without it QWENTTS_VOICE is used, then serena.

    Returns:
        Audio bytes in WAV format (24000 Hz, 16-bit PCM, mono).

    Raises:
        EngineNotAvailableError: torch, qwen-tts or soundfile is not installed.
        ValidationError: Text exceeds MAX_TEXT_LENGTH or has no letter or digit,
            the language is not supported, or the voice is invalid or unknown.
        TTSException: QWENTTS_VOICE is invalid, or loading or synthesis failed.
    """
    if not AVAILABLE:
        raise EngineNotAvailableError(
            "Qwen3-TTS not available. Install with:\n"
            "   ttsgen --install qwentts\n"
            "See docs/QWENTTS.md for setup instructions."
        )
    if len(text) > MAX_TEXT_LENGTH:
        raise ValidationError(f"Text too long for qwentts: {len(text)} > {MAX_TEXT_LENGTH}")
    language = language_name(config.get("language", "en"))
    kind, target = resolve_requested_voice(config)
    # A chunk with nothing to pronounce can run to MAX_NEW_TOKENS without an end token.
    chunks = [chunk for chunk in chunk_text(text, CHUNK_CHARS) if any(char.isalnum() for char in chunk)]
    try:
        # Loaded before the empty-text check, so the server warmup with "." loads the checkpoint.
        model = get_model(checkpoint_for(kind))
        if not chunks:
            raise ValidationError("Text cannot be empty for qwentts: nothing in it can be pronounced")
        samples, sample_rate = synthesize_chunks(model, kind, target, chunks, language)
        return samples_to_wav_bytes(samples, sample_rate)
    except TTSException:
        raise
    except Exception as exc:
        raise TTSException(f"Qwen3-TTS generation failed ({type(exc).__name__}): {exc}") from exc


def list_voices(language: str = "en") -> dict:
    """List the preset speakers and the sample names selectable as `voice`, plus the default.

    Cheap on purpose: a directory listing and a static table, no torch and no model load.

    Args:
        language: Ignored; every speaker and sample speaks every supported language.

    Returns:
        Dict with 'voices' (the preset speakers, then the sample names that are
        not also a speaker name) and 'default' (QWENTTS_VOICE, else serena).
    """
    samples = [name for name in list_sample_files() if name.lower() not in PRESET_SPEAKERS]
    return {"voices": [*PRESET_SPEAKERS, *samples], "default": env_voice() or DEFAULT_QWENTTS_VOICE}


def main():
    """Module entrypoint placeholder - this file is import-only."""
    pass


if __name__ == "__main__":
    main()
