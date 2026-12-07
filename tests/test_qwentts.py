#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for engines/qwentts.py and install/qwentts.py, the Qwen3-TTS engine.

`qwen_tts`, `torch` and `soundfile` are faked in sys.modules, so no model is
downloaded and no GPU is touched. The fake model records every call and
answers with a block of samples whose length follows the text.
"""

import importlib
import io
import os
import sys
import threading
import time
import types
import wave

import numpy as np
import pytest

# Local imports
import engines
import install
import libs.models
from libs.exceptions import EngineNotAvailableError, TTSException, ValidationError
from libs.models import QWENTTS_CHECKPOINT_FILES, collect_engine_rows, engine_model_sources

SAMPLES_PER_CHAR = 10


class FakeModel:
    """Stand-in for Qwen3TTSModel that records loads and generate calls."""

    loads: list = []
    calls: list = []
    prompts: list = []
    sample_rate = 24000

    def __init__(self, source, kwargs):
        """Remember what the checkpoint was loaded from and with which arguments."""
        self.source = source
        self.kwargs = kwargs

    @classmethod
    def from_pretrained(cls, source, **kwargs):
        """Record the load and return a fresh fake model."""
        FakeModel.loads.append({"source": source, **kwargs})
        return cls(source, kwargs)

    def answer(self, method, kwargs):
        """Record a generate call and return samples proportional to the text."""
        FakeModel.calls.append({"method": method, "source": self.source, **kwargs})
        return [np.full(len(kwargs["text"]) * SAMPLES_PER_CHAR, 0.25, dtype=np.float32)], FakeModel.sample_rate

    def create_voice_clone_prompt(self, **kwargs):
        """Record the reusable cloning prompt and return a token standing for it."""
        FakeModel.prompts.append(kwargs)
        return {"prompt": len(FakeModel.prompts)}

    def generate_custom_voice(self, **kwargs):
        """Answer a preset-speaker request."""
        return self.answer("custom_voice", kwargs)

    def generate_voice_clone(self, **kwargs):
        """Answer a cloning request."""
        return self.answer("voice_clone", kwargs)


def make_fake_torch(cuda=False):
    """Fake `torch` with cuda.is_available and the two dtypes the engine picks."""
    fake = types.ModuleType("torch")
    fake.cuda = types.SimpleNamespace(is_available=lambda: cuda)
    fake.bfloat16 = "bfloat16"
    fake.float32 = "float32"
    return fake


def make_fake_qwen_tts():
    """Fake `qwen_tts` exposing FakeModel as Qwen3TTSModel."""
    fake = types.ModuleType("qwen_tts")
    fake.Qwen3TTSModel = FakeModel
    return fake


def write_checkpoint(local_dir, files=QWENTTS_CHECKPOINT_FILES):
    """Write the given files of a snapshot into local_dir."""
    for name in files:
        path = os.path.join(str(local_dir), name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as checkpoint_file:
            checkpoint_file.write("x")


def make_fake_hub(downloads):
    """Fake `huggingface_hub` whose snapshot_download records the call and writes a complete snapshot."""
    fake = types.ModuleType("huggingface_hub")

    def snapshot_download(repo_id, local_dir):
        """Record the download and write the files of a complete snapshot."""
        downloads.append((repo_id, local_dir))
        write_checkpoint(local_dir)

    fake.snapshot_download = snapshot_download
    return fake


def make_fake_soundfile():
    """Fake `soundfile.write` that encodes float samples as a real 16-bit WAV."""
    fake = types.ModuleType("soundfile")

    def write(buffer, samples, sample_rate, format="WAV", subtype="PCM_16"):
        """Write the samples as 16-bit mono PCM into the buffer."""
        assert (format, subtype) == ("WAV", "PCM_16")
        pcm = (np.asarray(samples) * 32767).astype("<i2")
        with wave.open(buffer, "wb") as wav_file:
            wav_file.setnchannels(1)
            wav_file.setsampwidth(2)
            wav_file.setframerate(sample_rate)
            wav_file.writeframes(pcm.tobytes())

    fake.write = write
    return fake


@pytest.fixture
def engine(monkeypatch, tmp_path):
    """Import engines.qwentts against the fakes, with tmp models and samples directories."""
    FakeModel.loads = []
    FakeModel.calls = []
    FakeModel.prompts = []
    FakeModel.sample_rate = 24000
    FakeModel.downloads = []
    monkeypatch.setitem(sys.modules, "huggingface_hub", make_fake_hub(FakeModel.downloads))
    monkeypatch.setitem(sys.modules, "torch", make_fake_torch())
    monkeypatch.setitem(sys.modules, "qwen_tts", make_fake_qwen_tts())
    monkeypatch.setitem(sys.modules, "soundfile", make_fake_soundfile())
    monkeypatch.delitem(sys.modules, "engines.qwentts", raising=False)
    for key in ("QWENTTS_MODEL", "QWENTTS_CLONE_MODEL", "QWENTTS_VOICE", "QWENTTS_DEVICE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("QWENTTS_MODELS", str(tmp_path / "models"))
    samples = tmp_path / "samples"
    samples.mkdir()
    monkeypatch.setenv("COQUITTS_SAMPLES", str(samples))
    module = importlib.import_module("engines.qwentts")
    module.QWEN_CACHE.clear()
    return module


def add_sample(tmp_path, name, transcript=None):
    """Create <samples>/<name>.wav, and <name>.txt when a transcript is given; return the WAV path."""
    wav_path = tmp_path / "samples" / f"{name}.wav"
    wav_path.write_bytes(b"RIFF")
    if transcript is not None:
        (tmp_path / "samples" / f"{name}.txt").write_text(transcript, encoding="utf-8")
    return str(wav_path)


def read_wav(audio):
    """Return (channels, sample width, rate, frames) of WAV bytes."""
    with wave.open(io.BytesIO(audio), "rb") as wav_file:
        return wav_file.getnchannels(), wav_file.getsampwidth(), wav_file.getframerate(), wav_file.getnframes()


# Availability


def test_is_available_true_with_fakes(engine):
    """With torch, qwen_tts and soundfile importable the engine reports itself usable."""
    assert engine.is_available() is True


@pytest.mark.parametrize("missing", ["torch", "qwen_tts", "soundfile"])
def test_is_available_false_without_a_dependency(monkeypatch, missing):
    """Each optional dependency is required: without it the module imports with AVAILABLE False."""
    monkeypatch.setitem(sys.modules, "torch", make_fake_torch())
    monkeypatch.setitem(sys.modules, "qwen_tts", make_fake_qwen_tts())
    monkeypatch.setitem(sys.modules, "soundfile", make_fake_soundfile())
    monkeypatch.setitem(sys.modules, missing, None)
    monkeypatch.delitem(sys.modules, "engines.qwentts", raising=False)
    module = importlib.import_module("engines.qwentts")
    assert module.is_available() is False


def test_generate_raises_engine_not_available_when_flag_off(engine, monkeypatch):
    """Synthesis refuses to run while the engine is marked unavailable."""
    monkeypatch.setattr(engine, "AVAILABLE", False)
    with pytest.raises(EngineNotAvailableError, match="ttsgen --install qwentts"):
        engine.generate("hello", {"language": "en"})


# Models directory and checkpoint resolution


def test_models_directory_env_absolute(engine, monkeypatch, tmp_path):
    """An absolute QWENTTS_MODELS is used as given."""
    monkeypatch.setenv("QWENTTS_MODELS", str(tmp_path / "elsewhere"))
    assert engine.get_models_directory() == str(tmp_path / "elsewhere")


@pytest.mark.parametrize("configured", [None, "cache/qwentts"])
def test_models_directory_is_project_cache_from_any_cwd(engine, monkeypatch, tmp_path, configured):
    """Unset or relative QWENTTS_MODELS means <project>/cache/qwentts wherever the process runs."""
    monkeypatch.chdir(tmp_path)
    if configured is None:
        monkeypatch.delenv("QWENTTS_MODELS", raising=False)
    else:
        monkeypatch.setenv("QWENTTS_MODELS", configured)
    project_root = os.path.dirname(os.path.dirname(os.path.abspath(engine.__file__)))
    assert engine.get_models_directory() == os.path.join(project_root, "cache", "qwentts")


def local_checkpoint(tmp_path, name):
    """Return the path the engine loads a checkpoint from: <models dir>/<name>."""
    return str(tmp_path / "models" / name)


def test_missing_checkpoint_is_downloaded_into_the_models_dir(engine, tmp_path):
    """A checkpoint not on disk is downloaded into <models dir>/<name> and loaded from there."""
    local_dir = local_checkpoint(tmp_path, "Qwen3-TTS-12Hz-1.7B-CustomVoice")
    engine.generate("hello", {"language": "en", "voice": "ryan"})
    assert FakeModel.downloads == [("Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice", local_dir)]
    assert FakeModel.loads == [{"source": local_dir, "device_map": "cpu", "dtype": "float32"}]


def test_complete_local_checkpoint_loads_without_a_download(engine, tmp_path):
    """A complete snapshot in <models dir>/<name> is loaded as it is."""
    local_dir = local_checkpoint(tmp_path, "Qwen3-TTS-12Hz-1.7B-CustomVoice")
    write_checkpoint(local_dir)
    engine.generate("hello", {"language": "en", "voice": "ryan"})
    assert FakeModel.downloads == []
    assert FakeModel.loads == [{"source": local_dir, "device_map": "cpu", "dtype": "float32"}]


@pytest.mark.parametrize("missing", QWENTTS_CHECKPOINT_FILES)
def test_incomplete_local_checkpoint_is_completed(engine, tmp_path, missing):
    """A snapshot missing any one file (an interrupted download) is downloaded again before the load."""
    local_dir = local_checkpoint(tmp_path, "Qwen3-TTS-12Hz-1.7B-CustomVoice")
    write_checkpoint(local_dir, [name for name in QWENTTS_CHECKPOINT_FILES if name != missing])
    engine.generate("hello", {"language": "en", "voice": "ryan"})
    assert FakeModel.downloads == [("Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice", local_dir)]
    assert len(FakeModel.loads) == 1


def test_failed_download_names_the_installer(engine, monkeypatch):
    """A download error is a TTSException that tells the user to run the installer, and nothing loads."""

    def broken(repo_id, local_dir):
        """Fail like a network error."""
        raise OSError("connection reset")

    monkeypatch.setattr(sys.modules["huggingface_hub"], "snapshot_download", broken)
    with pytest.raises(TTSException) as excinfo:
        engine.generate("hello", {"language": "en", "voice": "ryan"})
    assert not isinstance(excinfo.value, ValidationError)
    assert "ttsgen --install qwentts" in str(excinfo.value)
    assert "OSError: connection reset" in str(excinfo.value)
    assert FakeModel.loads == []


def test_download_that_leaves_the_snapshot_incomplete_is_an_error(engine, monkeypatch):
    """A download that returns without the weights is refused before the load."""
    monkeypatch.setattr(sys.modules["huggingface_hub"], "snapshot_download", lambda repo_id, local_dir: None)
    with pytest.raises(TTSException, match="is incomplete; run `ttsgen --install qwentts`"):
        engine.generate("hello", {"language": "en", "voice": "ryan"})
    assert FakeModel.loads == []


def test_cuda_loads_bfloat16_on_the_first_gpu(engine, monkeypatch):
    """With CUDA available the checkpoint goes to cuda:0 in bfloat16."""
    monkeypatch.setattr(engine, "torch", make_fake_torch(cuda=True))
    engine.generate("hello", {"language": "en", "voice": "ryan"})
    assert (FakeModel.loads[0]["device_map"], FakeModel.loads[0]["dtype"]) == ("cuda:0", "bfloat16")
    assert "attn_implementation" not in FakeModel.loads[0]


def test_device_env_overrides_cuda(engine, monkeypatch):
    """QWENTTS_DEVICE=cpu keeps the model on the CPU, in float32, even where CUDA exists."""
    monkeypatch.setattr(engine, "torch", make_fake_torch(cuda=True))
    monkeypatch.setenv("QWENTTS_DEVICE", "cpu")
    engine.generate("hello", {"language": "en", "voice": "ryan"})
    assert (FakeModel.loads[0]["device_map"], FakeModel.loads[0]["dtype"]) == ("cpu", "float32")


# Languages


@pytest.mark.parametrize(
    "code, name",
    [
        ("en", "English"),
        ("zh", "Chinese"),
        ("ja", "Japanese"),
        ("ko", "Korean"),
        ("de", "German"),
        ("fr", "French"),
        ("ru", "Russian"),
        ("pt", "Portuguese"),
        ("es", "Spanish"),
        ("it", "Italian"),
    ],
)
def test_language_code_reaches_the_model_as_its_name(engine, code, name):
    """Each supported 2-letter code is passed on as the language name the Qwen3-TTS API takes."""
    engine.generate("hello", {"language": code, "voice": "ryan"})
    assert FakeModel.calls[-1]["language"] == name


def test_missing_language_means_english(engine):
    """A request without a language is spoken in English."""
    engine.generate("hello", {"voice": "ryan"})
    assert FakeModel.calls[-1]["language"] == "English"


@pytest.mark.parametrize("language", ["pl", "hi", "auto", ""])
def test_unsupported_language_is_refused_before_any_model_load(engine, language):
    """A language outside the ten is a ValidationError, raised before a checkpoint loads."""
    with pytest.raises(ValidationError) as excinfo:
        engine.generate("hello", {"language": language, "voice": "ryan"})
    assert str(excinfo.value) == f"Language '{language}' is not supported by qwentts"
    assert FakeModel.loads == []


# Voices


@pytest.mark.parametrize("voice", ["ryan", "Ryan", "ONO_ANNA"])
def test_preset_speaker_goes_to_the_custom_voice_model(engine, tmp_path, voice):
    """A preset speaker, in any case, is spoken by the CustomVoice checkpoint through generate_custom_voice."""
    engine.generate("hello", {"language": "en", "voice": voice})
    call = FakeModel.calls[-1]
    assert call["method"] == "custom_voice"
    assert call["speaker"] == voice.lower()
    assert call["source"] == local_checkpoint(tmp_path, "Qwen3-TTS-12Hz-1.7B-CustomVoice")
    assert call["non_streaming_mode"] is True
    assert call["max_new_tokens"] == engine.MAX_NEW_TOKENS


def test_sample_without_transcript_clones_from_the_speaker_embedding(engine, tmp_path):
    """A sample name goes to the Base checkpoint with x_vector_only_mode and no ref_text."""
    wav_path = add_sample(tmp_path, "maria")
    engine.generate("hello", {"language": "ru", "voice": "maria"})
    assert FakeModel.prompts == [{"ref_audio": wav_path, "ref_text": None, "x_vector_only_mode": True}]
    call = FakeModel.calls[-1]
    assert call["method"] == "voice_clone"
    assert call["source"] == local_checkpoint(tmp_path, "Qwen3-TTS-12Hz-0.6B-Base")
    assert call["voice_clone_prompt"] == {"prompt": 1}
    assert call["non_streaming_mode"] is True
    assert call["max_new_tokens"] == engine.MAX_NEW_TOKENS
    assert call["language"] == "Russian"


def test_clone_prompt_is_built_once_for_all_chunks(engine, tmp_path):
    """A long text clones every chunk from one prompt instead of re-encoding the reference per chunk."""
    add_sample(tmp_path, "maria")
    text = " ".join(f"Sentence number {index} is here to make the text long enough." for index in range(20))
    engine.generate(text, {"language": "en", "voice": "maria"})
    assert len(FakeModel.calls) > 1
    assert len(FakeModel.prompts) == 1
    assert all(call["voice_clone_prompt"] == {"prompt": 1} for call in FakeModel.calls)


def test_sample_with_transcript_clones_in_context(engine, tmp_path):
    """<name>.txt next to the sample becomes ref_text and turns x_vector_only_mode off."""
    add_sample(tmp_path, "maria", transcript="  The words of the recording.\n")
    engine.generate("hello", {"language": "en", "voice": "maria"})
    prompt = FakeModel.prompts[-1]
    assert prompt["ref_text"] == "The words of the recording."
    assert prompt["x_vector_only_mode"] is False


def test_blank_transcript_counts_as_none(engine, tmp_path):
    """An empty <name>.txt cannot drive in-context cloning, so the speaker embedding is used."""
    add_sample(tmp_path, "maria", transcript="  \n")
    engine.generate("hello", {"language": "en", "voice": "maria"})
    assert FakeModel.prompts[-1]["x_vector_only_mode"] is True


def test_unknown_voice_is_a_validation_error_without_a_path(engine, tmp_path):
    """A voice that is neither a speaker nor a sample is refused with no server path and no load."""
    with pytest.raises(ValidationError) as excinfo:
        engine.generate("hello", {"language": "en", "voice": "ghost"})
    assert str(excinfo.value) == "Unknown voice 'ghost' for qwentts"
    assert str(tmp_path) not in str(excinfo.value)
    assert FakeModel.loads == []


@pytest.mark.parametrize("voice", ["../maria", "a.b", "x" * 49])
def test_invalid_voice_name_is_a_validation_error(engine, tmp_path, voice):
    """A name the samples directory cannot hold is refused by the traversal guard."""
    add_sample(tmp_path, "maria")
    with pytest.raises(ValidationError, match="Invalid voice name"):
        engine.generate("hello", {"language": "en", "voice": voice})
    assert FakeModel.loads == []


def test_without_a_voice_serena_speaks(engine):
    """A request that names no voice and no QWENTTS_VOICE uses the serena speaker."""
    engine.generate("hello", {"language": "en"})
    assert FakeModel.calls[-1]["speaker"] == "serena"


def test_env_voice_is_read_at_call_time(engine, monkeypatch, tmp_path):
    """QWENTTS_VOICE set after import picks the voice for requests that name none, a sample included."""
    monkeypatch.setenv("QWENTTS_VOICE", "aiden")
    engine.generate("hello", {"language": "en"})
    assert FakeModel.calls[-1]["speaker"] == "aiden"
    add_sample(tmp_path, "maria")
    monkeypatch.setenv("QWENTTS_VOICE", "maria")
    engine.generate("hello", {"language": "en"})
    assert FakeModel.calls[-1]["method"] == "voice_clone"


def test_request_voice_beats_env_voice(engine, monkeypatch):
    """config['voice'] wins over QWENTTS_VOICE."""
    monkeypatch.setenv("QWENTTS_VOICE", "aiden")
    engine.generate("hello", {"language": "en", "voice": "sohee"})
    assert FakeModel.calls[-1]["speaker"] == "sohee"


def test_unknown_env_voice_is_a_server_error(engine, monkeypatch):
    """A bad QWENTTS_VOICE is a misconfiguration (TTSException), not the client's ValidationError."""
    monkeypatch.setenv("QWENTTS_VOICE", "ghost")
    with pytest.raises(TTSException) as excinfo:
        engine.generate("hello", {"language": "en"})
    assert not isinstance(excinfo.value, ValidationError)
    assert "QWENTTS_VOICE" in str(excinfo.value)


def test_model_env_is_read_at_call_time(engine, monkeypatch, tmp_path):
    """QWENTTS_MODEL and QWENTTS_CLONE_MODEL set after import choose the checkpoints."""
    add_sample(tmp_path, "maria")
    monkeypatch.setenv("QWENTTS_MODEL", "Qwen3-TTS-12Hz-0.6B-CustomVoice")
    monkeypatch.setenv("QWENTTS_CLONE_MODEL", "Qwen3-TTS-12Hz-1.7B-Base")
    engine.generate("hello", {"language": "en", "voice": "ryan"})
    engine.generate("hello", {"language": "en", "voice": "maria"})
    assert [load["source"] for load in FakeModel.loads] == [
        local_checkpoint(tmp_path, "Qwen3-TTS-12Hz-0.6B-CustomVoice"),
        local_checkpoint(tmp_path, "Qwen3-TTS-12Hz-1.7B-Base"),
    ]


# Text


@pytest.mark.parametrize("text", ["", "   ", ".", "?! ...", "- -"])
def test_text_without_letters_or_digits_is_refused_after_the_load(engine, tmp_path, text):
    """Nothing to pronounce is a ValidationError, raised after the checkpoint loads and before any call.

    The server warmup sends '.', so the load is what makes the warmup warm the engine.
    """
    with pytest.raises(ValidationError, match="nothing in it can be pronounced"):
        engine.generate(text, {"language": "en"})
    assert [load["source"] for load in FakeModel.loads] == [local_checkpoint(tmp_path, "Qwen3-TTS-12Hz-1.7B-CustomVoice")]
    assert FakeModel.calls == []


def test_warmup_text_loads_the_clone_checkpoint_for_a_sample_voice(engine, monkeypatch, tmp_path):
    """With QWENTTS_VOICE naming a sample, the warmup loads the Base checkpoint that voice uses."""
    add_sample(tmp_path, "maria")
    monkeypatch.setenv("QWENTTS_VOICE", "maria")
    with pytest.raises(ValidationError):
        engine.generate(".", {"language": "ru"})
    assert [load["source"] for load in FakeModel.loads] == [local_checkpoint(tmp_path, "Qwen3-TTS-12Hz-0.6B-Base")]


def test_text_too_long_is_refused(engine):
    """Text past MAX_TEXT_LENGTH is a ValidationError."""
    with pytest.raises(ValidationError, match="Text too long for qwentts"):
        engine.generate("a" * (engine.MAX_TEXT_LENGTH + 1), {"language": "en"})
    assert FakeModel.loads == []


def test_long_text_is_split_and_concatenated(engine):
    """Text longer than CHUNK_CHARS is spoken chunk by chunk, in order, and the samples are joined."""
    sentences = [f"Sentence number {index} is here to make the text long enough." for index in range(20)]
    text = " ".join(sentences)
    audio = engine.generate(text, {"language": "en", "voice": "ryan"})
    texts = [call["text"] for call in FakeModel.calls]
    assert len(texts) > 1
    assert all(len(chunk) <= engine.CHUNK_CHARS for chunk in texts)
    assert " ".join(texts) == text
    assert read_wav(audio)[3] == sum(len(chunk) for chunk in texts) * SAMPLES_PER_CHAR


def test_chunk_without_letters_is_not_sent(engine):
    """A chunk holding only punctuation never reaches the model, where it could run without an end."""
    text = "Hello there.\n" + "." * (engine.CHUNK_CHARS + 100) + "\nGoodbye now."
    engine.generate(text, {"language": "en", "voice": "ryan"})
    assert [call["text"] for call in FakeModel.calls] == ["Hello there.", "Goodbye now."]


def test_output_is_24khz_mono_16bit_wav(engine):
    """The audio is WAV bytes encoded in memory: 24000 Hz, mono, 16-bit."""
    audio = engine.generate("hello", {"language": "en", "voice": "ryan"})
    assert read_wav(audio) == (1, 2, 24000, len("hello") * SAMPLES_PER_CHAR)


def test_output_rate_follows_the_model(engine):
    """The WAV carries the rate the model reports, not a hard-coded one."""
    FakeModel.sample_rate = 16000
    audio = engine.generate("hello", {"language": "en", "voice": "ryan"})
    assert read_wav(audio)[2] == 16000


# Errors


def test_model_failure_is_wrapped_as_tts_exception(engine, monkeypatch):
    """A crash inside the model surfaces as a TTSException naming the error type."""

    def crash(self, **kwargs):
        """Fail the way a CUDA error would."""
        raise RuntimeError("device-side assert")

    monkeypatch.setattr(FakeModel, "generate_custom_voice", crash)
    with pytest.raises(TTSException) as excinfo:
        engine.generate("hello", {"language": "en", "voice": "ryan"})
    assert not isinstance(excinfo.value, ValidationError)
    assert str(excinfo.value) == "Qwen3-TTS generation failed (RuntimeError): device-side assert"


def test_tts_exception_is_not_wrapped_twice(engine, monkeypatch):
    """A TTSException raised below generate keeps its own message."""

    def refuse(self, **kwargs):
        """Raise an already descriptive TTSException."""
        raise TTSException("out of memory")

    monkeypatch.setattr(FakeModel, "generate_custom_voice", refuse)
    with pytest.raises(TTSException) as excinfo:
        engine.generate("hello", {"language": "en", "voice": "ryan"})
    assert str(excinfo.value) == "out of memory"


# Cache and locks


def test_model_is_loaded_once_per_checkpoint(engine, tmp_path):
    """Repeated requests reuse the model; the speaker and the cloning checkpoint are cached apart."""
    add_sample(tmp_path, "maria")
    engine.generate("one", {"language": "en", "voice": "ryan"})
    engine.generate("two", {"language": "en", "voice": "serena"})
    engine.generate("three", {"language": "en", "voice": "maria"})
    engine.generate("four", {"language": "en", "voice": "maria"})
    assert len(FakeModel.loads) == 2
    assert set(engine.QWEN_CACHE) == {
        (local_checkpoint(tmp_path, "Qwen3-TTS-12Hz-1.7B-CustomVoice"), "cpu", "float32"),
        (local_checkpoint(tmp_path, "Qwen3-TTS-12Hz-0.6B-Base"), "cpu", "float32"),
    }


def test_device_is_part_of_the_cache_key(engine, monkeypatch, tmp_path):
    """The same checkpoint on another device or dtype is a separate cache entry."""
    engine.generate("hello", {"language": "en", "voice": "ryan"})
    monkeypatch.setattr(engine, "torch", make_fake_torch(cuda=True))
    engine.generate("hello", {"language": "en", "voice": "ryan"})
    assert len(FakeModel.loads) == 2
    assert (local_checkpoint(tmp_path, "Qwen3-TTS-12Hz-1.7B-CustomVoice"), "cuda:0", "bfloat16") in engine.QWEN_CACHE


def test_inference_holds_the_lock(engine, monkeypatch, tmp_path):
    """Both generate methods run while INFERENCE_LOCK is held."""
    held = []

    def custom_voice(self, **kwargs):
        """Record whether the lock is held, then answer."""
        held.append(engine.INFERENCE_LOCK.locked())
        return self.answer("custom_voice", kwargs)

    def voice_clone(self, **kwargs):
        """Record whether the lock is held, then answer."""
        held.append(engine.INFERENCE_LOCK.locked())
        return self.answer("voice_clone", kwargs)

    monkeypatch.setattr(FakeModel, "generate_custom_voice", custom_voice)
    monkeypatch.setattr(FakeModel, "generate_voice_clone", voice_clone)
    add_sample(tmp_path, "maria")
    engine.generate("hello", {"language": "en", "voice": "ryan"})
    engine.generate("hello", {"language": "en", "voice": "maria"})
    assert held == [True, True]


def run_threads(target, count=4):
    """Start `count` threads on `target` and wait for all of them."""
    threads = [threading.Thread(target=target) for unused in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


def test_concurrent_first_load_builds_one_model(engine, monkeypatch):
    """Four threads generating at once against an empty cache load the checkpoint once."""
    original = FakeModel.from_pretrained.__func__

    def slow_load(cls, source, **kwargs):
        """Load slowly enough for the threads to overlap."""
        time.sleep(0.05)
        return original(cls, source, **kwargs)

    monkeypatch.setattr(FakeModel, "from_pretrained", classmethod(slow_load))
    run_threads(lambda: engine.generate("hello", {"language": "en", "voice": "ryan"}))
    assert len(FakeModel.loads) == 1
    assert len(FakeModel.calls) == 4


def test_inference_is_serialised_across_threads(engine, monkeypatch):
    """Four threads never have two generate calls inside the model at once."""
    state = {"inside": 0, "overlap": 0}
    guard = threading.Lock()

    def overlapping(self, **kwargs):
        """Count callers inside the model at the same time."""
        with guard:
            state["inside"] += 1
            state["overlap"] += state["inside"] > 1
        time.sleep(0.02)
        with guard:
            state["inside"] -= 1
        return self.answer("custom_voice", kwargs)

    monkeypatch.setattr(FakeModel, "generate_custom_voice", overlapping)
    run_threads(lambda: engine.generate("hello", {"language": "en", "voice": "ryan"}))
    assert len(FakeModel.calls) == 4
    assert state["overlap"] == 0


# list_voices


def test_list_voices_lists_speakers_then_samples(engine, tmp_path):
    """The nine preset speakers come first, then the sample names, with serena as the default."""
    add_sample(tmp_path, "maria")
    add_sample(tmp_path, "adam")
    listing = engine.list_voices("en")
    assert listing == {"voices": [*engine.PRESET_SPEAKERS, "adam", "maria"], "default": "serena"}
    assert len(engine.PRESET_SPEAKERS) == 9


def test_list_voices_drops_a_sample_named_like_a_speaker(engine, tmp_path):
    """A sample named Ryan is unreachable (the speaker wins), so it is not listed twice."""
    add_sample(tmp_path, "Ryan")
    assert engine.list_voices()["voices"] == list(engine.PRESET_SPEAKERS)


def test_list_voices_default_follows_env(engine, monkeypatch):
    """QWENTTS_VOICE, read at call time, is the listed default."""
    monkeypatch.setenv("QWENTTS_VOICE", "maria")
    assert engine.list_voices()["default"] == "maria"


def test_list_voices_needs_no_model(engine, monkeypatch, tmp_path):
    """Listing works with the engine unavailable and loads nothing."""
    add_sample(tmp_path, "maria")
    monkeypatch.setattr(engine, "AVAILABLE", False)
    assert "maria" in engine.list_voices("ru")["voices"]
    assert FakeModel.loads == []


# Import-time side effects


def raise_on_call(*args, **kwargs):
    """Fail the test: the patched config loader must never run at engine import."""
    raise AssertionError("config loading must not happen at engine import time")


def test_import_does_not_load_config(engine, monkeypatch):
    """Importing the engine neither calls libs.config.load_config nor dotenv.load_dotenv."""
    import dotenv

    import libs.config

    monkeypatch.setattr(libs.config, "load_config", raise_on_call)
    monkeypatch.setattr(dotenv, "load_dotenv", raise_on_call)
    monkeypatch.setattr(dotenv, "find_dotenv", raise_on_call)
    importlib.reload(engine)


# libs.models registration


def test_models_registration_lists_checkpoint_directories(monkeypatch, tmp_path):
    """qwentts has a models directory and a pattern, and --list shows each checkpoint by its directory."""
    models_dir = tmp_path / "qwentts"
    for name in ("Qwen3-TTS-12Hz-0.6B-Base", "Qwen3-TTS-12Hz-1.7B-CustomVoice"):
        (models_dir / name).mkdir(parents=True)
        (models_dir / name / "config.json").write_text("{}")
    (models_dir / "partial").mkdir()
    monkeypatch.setenv("QWENTTS_MODELS", str(models_dir))
    monkeypatch.setattr(engines, "is_engine_available", lambda name: name == "qwentts")

    assert engine_model_sources()["qwentts"] == (str(models_dir), ["*/config.json"])
    rows = [row for row in collect_engine_rows() if row[0] == "qwentts"]
    assert rows == [
        ("qwentts", "installed", "Qwen3-TTS-12Hz-0.6B-Base"),
        ("qwentts", "installed", "Qwen3-TTS-12Hz-1.7B-CustomVoice"),
    ]


def test_models_default_directory_is_project_cache(monkeypatch):
    """Without QWENTTS_MODELS the checkpoints live in <project>/cache/qwentts."""
    monkeypatch.delenv("QWENTTS_MODELS", raising=False)
    expected = os.path.join(libs.models.PROJECT_ROOT, "cache", "qwentts")
    assert libs.models.models_directory("qwentts") == expected


# Installer


@pytest.fixture
def installer(monkeypatch, tmp_path):
    """Import install.qwentts with pip, torch install and the models directory stubbed out."""
    import install.qwentts as module

    pip_calls: list = []
    downloads: list = []
    torch_calls: list = []
    models_dir_calls: list = []
    monkeypatch.setattr(module, "pip_install", lambda packages, extra_args=None: pip_calls.append((packages, extra_args)))
    monkeypatch.setattr(module, "install_torch_choice", lambda non_interactive=False: torch_calls.append(non_interactive))

    def resolve_models_dir(**kwargs):
        """Record the arguments and answer with the test directory."""
        models_dir_calls.append(kwargs)
        return tmp_path

    monkeypatch.setattr(module, "resolve_models_dir", resolve_models_dir)
    monkeypatch.setitem(sys.modules, "huggingface_hub", make_fake_hub(downloads))
    for key in ("QWENTTS_MODEL", "QWENTTS_CLONE_MODEL"):
        monkeypatch.delenv(key, raising=False)
    return types.SimpleNamespace(
        module=module,
        install=module.install,
        pip_calls=pip_calls,
        downloads=downloads,
        torch_calls=torch_calls,
        models_dir_calls=models_dir_calls,
    )


def test_installer_is_registered():
    """`ttsgen --install qwentts` has an installer to dispatch to."""
    assert "qwentts" in install.INSTALLERS


def test_run_dispatches_to_the_qwentts_installer(monkeypatch):
    """install.run('qwentts') calls install.qwentts.install with the non-interactive flag."""
    import install.qwentts as module

    seen = []
    monkeypatch.setattr(module, "install", lambda non_interactive=False: seen.append(non_interactive) or 0)
    assert install.run("qwentts", non_interactive=True) == 0
    assert seen == [True]


def test_installer_installs_qwen_tts_without_its_pins(installer):
    """qwen-tts goes in with --no-deps and its runtime deps separately, never transformers==4.57.3."""
    assert installer.install(non_interactive=True) == 0
    assert installer.pip_calls[0] == (["qwen-tts==0.1.1"], ["--no-deps"])
    runtime, extra_args = installer.pip_calls[1]
    assert extra_args is None
    for package in ("transformers>=4.57.3,<5.0", "accelerate==1.12.0", "sox", "onnxruntime", "librosa", "einops", "soundfile"):
        assert package in runtime
    assert not any("gradio" in package or "==4.57.3" in package for package in runtime)
    assert installer.torch_calls == [True]


def test_installer_downloads_where_the_engine_loads(installer):
    """The installer resolves the directory from QWENTTS_MODELS, defaulting to <project>/cache/qwentts."""
    assert installer.install(non_interactive=True) == 0
    expected = installer.module.project_root() / "cache" / "qwentts"
    assert [(call["env_key"], call["default_dir"]) for call in installer.models_dir_calls] == [("QWENTTS_MODELS", expected)]
    assert os.path.join(libs.models.PROJECT_ROOT, "cache", "qwentts") == str(expected)


def test_installer_declined_download_succeeds_without_downloading(installer, monkeypatch):
    """Answering no to the download prompt installs the packages, downloads nothing and returns 0."""
    monkeypatch.setattr(installer.module, "warn_no_venv", lambda non_interactive=False: True)
    monkeypatch.setattr(installer.module, "prompt_yes_no", lambda question, default=True: False)
    assert installer.install(non_interactive=False) == 0
    assert installer.downloads == []
    assert len(installer.pip_calls) == 2


def test_installer_downloads_both_default_checkpoints(installer, tmp_path):
    """Non-interactive install downloads the CustomVoice and Base snapshots into <models>/<name>."""
    assert installer.install(non_interactive=True) == 0
    assert installer.downloads == [
        ("Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice", str(tmp_path / "Qwen3-TTS-12Hz-1.7B-CustomVoice")),
        ("Qwen/Qwen3-TTS-12Hz-0.6B-Base", str(tmp_path / "Qwen3-TTS-12Hz-0.6B-Base")),
    ]


def test_installer_skips_checkpoints_already_present(installer):
    """A second run, as the Docker entrypoint does on every start, downloads nothing."""
    assert installer.install(non_interactive=True) == 0
    assert installer.install(non_interactive=True) == 0
    assert len(installer.downloads) == 2


@pytest.mark.parametrize("missing", QWENTTS_CHECKPOINT_FILES)
def test_installer_completes_an_interrupted_download(installer, tmp_path, missing):
    """A checkpoint missing any one file of the snapshot is downloaded again."""
    partial = tmp_path / "Qwen3-TTS-12Hz-1.7B-CustomVoice"
    write_checkpoint(partial, [name for name in QWENTTS_CHECKPOINT_FILES if name != missing])
    assert installer.install(non_interactive=True) == 0
    assert installer.downloads[0][0] == "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice"


def test_installer_downloads_the_configured_checkpoints(installer, monkeypatch):
    """QWENTTS_MODEL and QWENTTS_CLONE_MODEL choose what is downloaded."""
    monkeypatch.setenv("QWENTTS_MODEL", "Qwen3-TTS-12Hz-0.6B-CustomVoice")
    monkeypatch.setenv("QWENTTS_CLONE_MODEL", "Qwen3-TTS-12Hz-1.7B-Base")
    assert installer.install(non_interactive=True) == 0
    assert [repo for repo, unused_dir in installer.downloads] == [
        "Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice",
        "Qwen/Qwen3-TTS-12Hz-1.7B-Base",
    ]


def test_installer_reports_a_failed_download(installer, monkeypatch):
    """A download error makes the installer return 1 instead of raising."""

    def broken(repo_id, local_dir):
        """Fail like a network error."""
        raise OSError("connection reset")

    monkeypatch.setattr(sys.modules["huggingface_hub"], "snapshot_download", broken)
    assert installer.install(non_interactive=True) == 1
