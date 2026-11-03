"""Local voice-note transcription. Audio never leaves this Mac: decode with ffmpeg (if on PATH) or PyAV
(bundles its own libs), transcribe with mlx-whisper on Apple silicon, delete the audio afterwards."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import numpy as np

# Multilingual (English + Hindi); the turbo model is the fast/accurate sweet spot. Override with the env var.
MODEL = os.environ.get("WORKBOT_WHISPER_MODEL", "mlx-community/whisper-large-v3-turbo")
SAMPLE_RATE = 16000
MAX_SECONDS = 600


def decode_ffmpeg(path: Path) -> np.ndarray:
    r = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-f", "f32le", "-ac", "1", "-ar", str(SAMPLE_RATE), "-"],
        capture_output=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError("ffmpeg could not decode the audio")
    return np.frombuffer(r.stdout, dtype=np.float32).copy()


def decode_pyav(path: Path) -> np.ndarray:
    import av

    resampler = av.AudioResampler(format="flt", layout="mono", rate=SAMPLE_RATE)
    chunks: list[np.ndarray] = []
    with av.open(str(path)) as container:
        stream = next(s for s in container.streams if s.type == "audio")
        for frame in container.decode(stream):
            for rf in resampler.resample(frame):
                chunks.append(rf.to_ndarray().reshape(-1))
        for rf in resampler.resample(None):
            chunks.append(rf.to_ndarray().reshape(-1))
    if not chunks:
        raise RuntimeError("no audio decoded")
    return np.concatenate(chunks).astype(np.float32)


def decode_audio(path: Path, prefer_ffmpeg: bool = True) -> np.ndarray:
    """-> 16 kHz mono float32 array. ffmpeg if available, otherwise (or if it fails) PyAV."""
    if prefer_ffmpeg and shutil.which("ffmpeg"):
        try:
            return decode_ffmpeg(path)
        except Exception:
            pass
    return decode_pyav(path)


def ensure_model() -> str:
    """Download the model into the local HF cache (done in --selftest, or on first voice note)."""
    from huggingface_hub import snapshot_download

    return snapshot_download(MODEL)


def transcribe(path: Path, prefer_ffmpeg: bool = True) -> str:
    """Blocking: decode + transcribe locally. Run it in a thread."""
    audio = decode_audio(path, prefer_ffmpeg)
    if len(audio) < SAMPLE_RATE * 0.2:
        return ""
    if len(audio) > SAMPLE_RATE * MAX_SECONDS:
        raise ValueError(f"voice note longer than {MAX_SECONDS // 60} minutes")
    import mlx_whisper

    res = mlx_whisper.transcribe(audio, path_or_hf_repo=MODEL, verbose=None)   # language auto-detected
    return (res.get("text") or "").strip()
