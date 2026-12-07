#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Qwen3-TTS installer - pip packages plus the CustomVoice and Base checkpoints.

`qwen-tts` pins transformers==4.57.3 and pulls gradio for its demo, so it is
installed without dependencies and its runtime dependencies are listed here:
a pinned transformers in the user site would shadow the copy coquitts uses.
Every checkpoint is a Hugging Face snapshot stored as `<models dir>/<name>`,
the directory engines/qwentts.py loads from. A checkpoint already on disk is
skipped, so the Docker entrypoint can run this on every start.
"""

import logging
import os
import traceback
from pathlib import Path

from install.common import (
    error,
    info,
    install_torch_choice,
    pip_install,
    project_root,
    prompt_yes_no,
    resolve_models_dir,
    success,
    warn,
    warn_no_venv,
)
from libs.models import qwentts_checkpoint_complete

logger = logging.getLogger(__name__)

QWEN_TTS_PACKAGE = "qwen-tts==0.1.1"
# The runtime dependencies of qwen-tts 0.1.1 without gradio and the transformers
# pin; `import qwen_tts` needs sox and onnxruntime even for the 12Hz models.
RUNTIME_PACKAGES = [
    "transformers>=4.57.3,<5.0",
    "accelerate==1.12.0",
    "sox",
    "onnxruntime",
    "librosa",
    "einops",
    "soundfile",
]
DEFAULT_MODEL = "Qwen3-TTS-12Hz-1.7B-CustomVoice"
DEFAULT_CLONE_MODEL = "Qwen3-TTS-12Hz-0.6B-Base"
HF_ORGANIZATION = "Qwen"


def models_dir(non_interactive: bool = False) -> Path:
    """Resolve (and create) the directory that holds the Qwen3-TTS checkpoints."""
    return resolve_models_dir(
        engine_label="Qwen3-TTS",
        env_key="QWENTTS_MODELS",
        default_dir=project_root() / "cache" / "qwentts",
        project_dir=project_root() / "cache" / "qwentts",
        non_interactive=non_interactive,
    )


def checkpoint_names() -> list[str]:
    """Return the checkpoints the engine loads: QWENTTS_MODEL and QWENTTS_CLONE_MODEL, or their defaults."""
    model = os.environ.get("QWENTTS_MODEL", "").strip() or DEFAULT_MODEL
    clone_model = os.environ.get("QWENTTS_CLONE_MODEL", "").strip() or DEFAULT_CLONE_MODEL
    return [model, clone_model]


def download_checkpoint(target: Path, name: str) -> None:
    """Download the `Qwen/<name>` snapshot into `<target>/<name>` unless it is already there."""
    local_dir = target / name
    if qwentts_checkpoint_complete(local_dir):
        info(f"{name} already present in {local_dir}, skipping")
        return
    # Late import: huggingface_hub arrives with transformers, installed moments ago.
    from huggingface_hub import snapshot_download

    info(f"\nDownloading {HF_ORGANIZATION}/{name} into {local_dir}...")
    snapshot_download(repo_id=f"{HF_ORGANIZATION}/{name}", local_dir=str(local_dir))
    success(f"{name} downloaded")


def install(non_interactive: bool = False) -> int:
    """Install qwen-tts and its dependencies, then download the checkpoints.

    Returns 0 on success (including a declined download), 1 when a download failed.
    """
    info("Qwen3-TTS Installer")

    if not warn_no_venv(non_interactive):
        warn("Installation cancelled.")
        return 0

    target = models_dir(non_interactive=non_interactive)
    info(f"Models directory: {target}")

    install_torch_choice(non_interactive=non_interactive)

    info(f"\nInstalling {QWEN_TTS_PACKAGE} (without its pinned dependencies)...")
    pip_install([QWEN_TTS_PACKAGE], extra_args=["--no-deps"])
    info("\nInstalling the qwen-tts runtime dependencies...")
    pip_install(RUNTIME_PACKAGES)

    names = checkpoint_names()
    if not non_interactive and not prompt_yes_no(f"\nDownload {' and '.join(names)} now?", default=True):
        success("\nInstallation complete (the checkpoints download on first use).")
        return 0
    try:
        for name in names:
            download_checkpoint(target, name)
    except Exception as exc:
        error(f"Download failed: {type(exc).__name__}: {exc}\n{traceback.format_exc()}")
        return 1

    success("\nInstallation complete!")
    info(f"Models in: {target}")
    info("Usage:")
    logger.info('  ttsgen "Hello world" --engine qwentts')
    logger.info('  QWENTTS_VOICE=ryan ttsgen "Hello" --engine qwentts')
    return 0


def main():
    """Module entrypoint placeholder - this file is import-only."""
    pass


if __name__ == "__main__":
    main()
