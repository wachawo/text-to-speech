# Qwen3-TTS (qwentts)

Offline neural TTS using [Qwen3-TTS](https://github.com/QwenLM/Qwen3-TTS)
through its Python package [`qwen-tts`](https://pypi.org/project/qwen-tts/).
The engine speaks with nine preset speakers and clones a voice from the same
samples directory `coquitts` uses. Ten languages, 24 kHz output, a GPU is
recommended.

## Quick install

```bash
ttsgen --install qwentts
```

That command:
1. Asks where to store the models (see [Configuration](#configuration)).
2. Installs PyTorch from an explicit wheel index (`whl/cpu` or `whl/cu121`,
   interactive prompt), as the other torch engines do.
3. Installs `qwen-tts==0.1.1` **without its dependencies**, then its runtime
   dependencies: `transformers>=4.57.3,<5.0`, `accelerate==1.12.0`,
   `sox`, `onnxruntime`, `librosa`, `einops`, `soundfile`. Upstream pins
   `transformers==4.57.3` exactly and pulls `gradio` for its demo; the pin would
   move the `transformers` that `coquitts` uses, and `gradio` is not needed.
4. Downloads the two checkpoints the engine loads, `QWENTTS_MODEL` and
   `QWENTTS_CLONE_MODEL` (about 7 GB for the defaults), from the Hugging Face
   Hub into `<QWENTTS_MODELS>/<name>`. A checkpoint already there is skipped,
   so the Docker entrypoint can run the installer on every start.

Use `--non-interactive` to accept the defaults (CPU torch, model directory
`cache/qwentts`, download without asking). In Docker, add `qwentts` to
`TTS_ENGINES` and the entrypoint installs it into `data/userbase` on start;
the compose files set `QWENTTS_MODELS=/opt/cache/qwentts`.

## Manual install

```bash
# PyTorch first, from the explicit index (cpu or cu121)
pip install torch torchaudio --index-url https://download.pytorch.org/whl/cu121

# qwen-tts without its pins, then what it needs at run time
pip install --no-deps qwen-tts==0.1.1
pip install "transformers>=4.57.3,<5.0" accelerate==1.12.0 sox onnxruntime librosa einops soundfile

# The checkpoints, one directory each
huggingface-cli download Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice --local-dir cache/qwentts/Qwen3-TTS-12Hz-1.7B-CustomVoice
huggingface-cli download Qwen/Qwen3-TTS-12Hz-0.6B-Base --local-dir cache/qwentts/Qwen3-TTS-12Hz-0.6B-Base
```

`sox` and `onnxruntime` are imported by `qwen_tts` itself even though the 12 Hz
models never use them. Two warnings at import are harmless: `SoX could not be
found!` (the `sox` binary is missing; `apt install sox` silences it) and
`flash-attn is not installed` (plain PyTorch attention is used).

## Usage

```bash
# English with the default speaker (serena)
ttsgen "Hello world" --engine qwentts

# Other languages
ttsgen "Привет, мир"  --engine qwentts --language ru
ttsgen "Hallo Welt"   --engine qwentts --language de
ttsgen "你好世界"      --engine qwentts --language zh

# Another preset speaker, or a sample to clone, as the default voice
QWENTTS_VOICE=ryan  ttsgen "Hello" --engine qwentts
QWENTTS_VOICE=maria ttsgen "Hello" --engine qwentts   # samples/maria.wav

# The server takes the voice per request
curl -X POST localhost:5052/api/tts \
  -H "Authorization: Bearer $TTS_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"text":"Hello world","engine":"qwentts","language":"en","voice":"aiden"}' \
  -o out.wav
```

The voice is picked, strongest first, from the request (`voice` of `/api/tts`,
`/api/history` and `/v1/audio/speech`, or the Voice field of the Studio), then
`QWENTTS_VOICE`, then `serena`. An unknown voice in a request is refused with a
400; an unknown `QWENTTS_VOICE` is a server error.

`GET /api/voices?engine=qwentts` lists the nine preset speakers, then the
sample names that are not also a speaker name. The listing loads no model.

## Preset speakers

Spoken by the CustomVoice checkpoint (`QWENTTS_MODEL`). Names are matched
case-insensitively. Every speaker speaks every supported language, best in its
own; none is a native Russian speaker, but Russian comes out intelligible.

| Voice | Description | Native language |
|---|---|---|
| `serena` *(default)* | Warm, gentle young female | Chinese |
| `vivian` | Bright, slightly edgy young female | Chinese |
| `uncle_fu` | Seasoned male, low mellow timbre | Chinese |
| `dylan` | Youthful male | Chinese (Beijing dialect) |
| `eric` | Lively male, slightly husky | Chinese (Sichuan dialect) |
| `ryan` | Dynamic male, strong rhythm | English |
| `aiden` | Sunny American male | English |
| `ono_anna` | Playful female | Japanese |
| `sohee` | Warm female | Korean |

With `--language zh`, `dylan` and `eric` speak their dialect.

## Voice cloning

Any voice that is not a preset speaker names a sample WAV in the samples
directory (`COQUITTS_SAMPLES`, default `samples`, `/opt/samples` in Docker),
the one `coquitts` clones from: `"voice": "maria"` is `samples/maria.wav`. The
Base checkpoint (`QWENTTS_CLONE_MODEL`) clones it. Samples are uploaded and
recorded as for `coquitts` (`POST /api/voices` with `engine=coquitts`, the
Voices screen, or `ttsrec`).

Two modes, chosen by the file next to the sample:

- **With a transcript.** `samples/maria.txt` holding the exact words spoken in
  `samples/maria.wav` (UTF-8) enables the in-context mode, which follows the
  reference voice more closely.
- **Without one.** Only the speaker embedding of the sample is used. No
  transcript is needed, at somewhat lower similarity.

Deleting a sample (`DELETE /api/voices/<name>` or the Voices screen) removes
its transcript too.

A few seconds of clean speech from one speaker is enough; the reference is
resampled to 24 kHz internally, so any rate works.

## Models

All checkpoints are Apache-2.0 and use the 12 Hz speech codec. Each carries its
own copy of the codec, so the separate tokenizer repository is not needed.

| Checkpoint | Size on disk | Role | Variable |
|---|---|---|---|
| `Qwen3-TTS-12Hz-1.7B-CustomVoice` *(default)* | 4.5 GB | Preset speakers | `QWENTTS_MODEL` |
| `Qwen3-TTS-12Hz-0.6B-CustomVoice` | 2.5 GB | Preset speakers, smaller | `QWENTTS_MODEL` |
| `Qwen3-TTS-12Hz-0.6B-Base` *(default)* | 2.5 GB | Voice cloning | `QWENTTS_CLONE_MODEL` |
| `Qwen3-TTS-12Hz-1.7B-Base` | 4.5 GB | Voice cloning, larger | `QWENTTS_CLONE_MODEL` |

The 1.7B-VoiceDesign checkpoint (a voice described in words, no speakers) is
not supported by this engine.

A checkpoint is always loaded from `<QWENTTS_MODELS>/<name>`. When that
directory misses a file of the snapshot (`config.json`, `model.safetensors`,
`speech_tokenizer/model.safetensors`), the first request downloads
`Qwen/<name>` into it, the same download the installer makes; a failed download
answers with an error that says to run `ttsgen --install qwentts`.
`ttsgen --list` shows the checkpoints found as their directory names, the value
`QWENTTS_MODEL` takes.

## Configuration

| Variable | Default | Notes |
|---|---|---|
| `QWENTTS_MODELS` | `cache/qwentts` | Directory holding one subdirectory per checkpoint; a relative path is anchored on the project root (see [ENGINES.md, "Where models live"](ENGINES.md#where-models-live)) |
| `QWENTTS_MODEL` | `Qwen3-TTS-12Hz-1.7B-CustomVoice` | Checkpoint of the preset speakers |
| `QWENTTS_CLONE_MODEL` | `Qwen3-TTS-12Hz-0.6B-Base` | Checkpoint that clones the samples |
| `QWENTTS_VOICE` | `serena` | Default voice: a preset speaker or a sample name; a request `voice` wins over it |
| `QWENTTS_DEVICE` | `cuda` when available, else `cpu` | `cuda` means `cuda:0`; any torch device map such as `cuda:1` works. bfloat16 on a GPU, float32 on the CPU |

Config precedence, strongest first: CLI flags > shell environment > `./ttsgen.conf` >
`~/.config/ttsgen.conf` > `./.env.local` > `./.env`. Files never override the
shell; `.env` is read only from the current directory.

## Supported languages

| `--language` | Qwen3-TTS language |
|---|---|
| `en` | English |
| `zh` | Chinese |
| `ja` | Japanese |
| `ko` | Korean |
| `de` | German |
| `fr` | French |
| `ru` | Russian |
| `pt` | Portuguese |
| `es` | Spanish |
| `it` | Italian |

Any other code is refused with a 400.

## Speed and memory

Measured on an NVIDIA GB10 (aarch64, unified memory) in bfloat16 without
flash-attn, short sentences, the model already loaded. Peak memory is
`torch.cuda.max_memory_allocated()`.

| Checkpoint | Mode | Load (cached) | Synthesis | Peak memory |
|---|---|---|---|---|
| 0.6B-CustomVoice | preset speaker | 17 s | 1.6-5.0 s for 2.8-4.5 s of audio | 2.15 GB |
| 1.7B-CustomVoice | preset speaker | 40 s | 2.7-3.5 s for 2.4-2.7 s of audio | 4.03 GB |
| 0.6B-Base | clone, no transcript | 17 s | 4.5 s for 3.3 s of audio | 2.49 GB |
| 0.6B-Base | clone, with transcript | 17 s | 2.8 s for 3.6 s of audio | 2.78 GB |

The 0.6B preset speakers take about 0.6 to 1.1 s of compute per second of
audio, a 0.6B clone up to about 1.4 s without a transcript, and the 1.7B
speakers 1.0 to 1.5 s. The first call after a load is slower, and a clone
request also encodes the reference sample once. The first download is the long part: 2.5 to 4.5 GB per
checkpoint. On the CPU the engine works but is far slower than real time.

Sampling is on, so the same text gives slightly different audio, and lengths,
from call to call.

## Output format

WAV, 16-bit PCM, mono, 24000 Hz. The engine splits a long text into chunks of
about 300 characters itself (keeping a cloned voice from drifting in pace) and
joins the audio; a request holds at most 50,000 characters. Synthesis runs one
request at a time per process: concurrent calls on one model contend instead of
running in parallel.

## Troubleshooting

**`Qwen3-TTS not available`**
Run `ttsgen --install qwentts`; the engine needs `torch`, `qwen-tts` and
`soundfile`.

**`cannot import name ...` from `transformers`, or an unexpected keyword at load**
Install the supported range: `pip install "transformers>=4.57.3,<5.0"`. Older
releases lack an argument the package passes, and transformers 5 is not
supported upstream.

**`ModuleNotFoundError: sox` or `onnxruntime`**
`qwen_tts` imports both at start; `pip install sox onnxruntime`.

**`Unknown voice '<name>' for qwentts`**
The voice is neither a preset speaker nor a `<name>.wav` in the samples
directory.

**CUDA out of memory**
Switch to the 0.6B checkpoints (`QWENTTS_MODEL=Qwen3-TTS-12Hz-0.6B-CustomVoice`),
or run on the CPU with `QWENTTS_DEVICE=cpu`.

## License

Code and weights are Apache-2.0
(<https://github.com/QwenLM/Qwen3-TTS>, <https://huggingface.co/Qwen>).
