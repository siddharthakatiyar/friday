"""Voice notes -> text, on this machine. The owner records a note in the web UI; the bot turns it into text here and handles that text
exactly like a typed message. No cloud speech API: the audio and the transcript never leave the Mac (SOC2), and the model is only ever
loaded from the local cache (the worker runs with HF_HUB_OFFLINE=1). The one network step is the one-time model download (`--setup`).

Engine: faster-whisper (CTranslate2, int8 on the CPU), an OPTIONAL dependency: `uv sync --extra voice`. Nothing here imports it in the bot
process. Each note is transcribed by a short-lived worker process (`python -m friday.voice --worker`), so the event loop never blocks, a
stuck transcription is killed at `voice.timeout_seconds`, and the model's memory is returned when the note is done. ffmpeg decodes
whatever the browser recorded (webm/opus, ogg, mp4/aac, wav) into 16 kHz mono samples, capped at `voice.max_seconds`.

Setup, once (also prints what is missing):  uv sync --frozen --extra voice && uv run --frozen python -m friday.voice --setup
Try a file:                                 uv run --frozen python -m friday.voice --file note.webm
"""
from __future__ import annotations

import argparse
import array
import asyncio
import importlib.util
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import time
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger("workbot")

SAMPLE_RATE = 16_000
SETUP_CMD = "uv sync --frozen --extra voice && uv run --frozen python -m friday.voice --setup"
# Upload cap per second of allowed audio: browsers record voice at 32-128 kbit/s (opus, aac); 64 KB/s (512 kbit/s) leaves room for wav-ish input.
BYTES_PER_SECOND = 64 * 1024
MIN_BYTES = 1024 * 1024
GRACE_S = 1                                     # the browser stops recording at the limit; its last chunk may run a moment past it
FFMPEG_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin")
# faster_whisper.utils._MODELS (1.2.x): the size names it accepts and the Hugging Face repo each one downloads. Copied so the readiness check
# does not import faster-whisper into the bot process.
MODELS = {
    "tiny.en": "Systran/faster-whisper-tiny.en", "tiny": "Systran/faster-whisper-tiny",
    "base.en": "Systran/faster-whisper-base.en", "base": "Systran/faster-whisper-base",
    "small.en": "Systran/faster-whisper-small.en", "small": "Systran/faster-whisper-small",
    "medium.en": "Systran/faster-whisper-medium.en", "medium": "Systran/faster-whisper-medium",
    "large-v1": "Systran/faster-whisper-large-v1", "large-v2": "Systran/faster-whisper-large-v2",
    "large-v3": "Systran/faster-whisper-large-v3", "large": "Systran/faster-whisper-large-v3",
    "distil-large-v2": "Systran/faster-distil-whisper-large-v2", "distil-medium.en": "Systran/faster-distil-whisper-medium.en",
    "distil-small.en": "Systran/faster-distil-whisper-small.en", "distil-large-v3": "Systran/faster-distil-whisper-large-v3",
    "distil-large-v3.5": "distil-whisper/distil-large-v3.5-ct2",
    "large-v3-turbo": "mobiuslabsgmbh/faster-whisper-large-v3-turbo", "turbo": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
}
# The container (webchat.sniff_audio's MIME type) -> the one ffmpeg demuxer allowed to open it.
FORMATS = {"audio/webm": "matroska", "audio/ogg": "ogg", "audio/mp4": "mov", "audio/wav": "wav", "audio/mpeg": "mp3"}
FORMAT_WHITELIST = "matroska,webm,ogg,mov,mp4,m4a,wav,mp3"
# What the worker may see of the environment: enough to find the model cache and ffmpeg, never the bot's tokens.
ENV_PASS = ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "HF_HOME", "HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE", "XDG_CACHE_HOME")

# one transcription at a time (each worker loads a model of a few hundred MB); per event loop, as asyncio primitives are bound to one
_gates: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = weakref.WeakKeyDictionary()


@dataclass(frozen=True)
class Result:
    ok: bool
    text: str = ""
    error: str = ""          # "" | off | missing | too_long | silent | decode | model | engine | timeout | failed
    detail: str = ""         # a short human reason, for the owner
    language: str = ""
    seconds: float = 0.0


def explain(r: Result) -> str:
    """What to tell the owner when a voice note could not be turned into text."""
    if r.error in ("off", "missing"):
        return r.detail
    if r.error == "silent":
        return "I couldn't make out any words in that voice note. Could you try again, or type it?"
    if r.error == "busy":
        return "Another voice note is being transcribed right now. Try this one again in a moment."
    if r.error == "too_long":
        return f"That voice note is too long for me ({r.detail}). Could you split it up, or type it?"
    return f"I couldn't transcribe that voice note ({r.detail or r.error}). Could you type it instead?"


def max_bytes(cfg: Any, upload_cap: int) -> int:
    """The largest voice note upload accepted: what `voice.max_seconds` of audio can reasonably weigh, never more than the general upload cap."""
    return max(1, min(upload_cap, max(MIN_BYTES, int(cfg.max_seconds) * BYTES_PER_SECOND)))


def find_ffmpeg() -> str | None:
    found = shutil.which("ffmpeg")
    if found:
        return found
    for d in FFMPEG_DIRS:                       # launchd's PATH may not include Homebrew
        p = Path(d) / "ffmpeg"
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    return None


def hub_cache() -> Path:
    """The Hugging Face hub cache faster-whisper downloads into (huggingface_hub's own lookup order)."""
    env = os.environ
    if env.get("HF_HUB_CACHE") or env.get("HUGGINGFACE_HUB_CACHE"):
        return Path(env.get("HF_HUB_CACHE") or env["HUGGINGFACE_HUB_CACHE"]).expanduser()
    if env.get("HF_HOME"):
        return Path(env["HF_HOME"]).expanduser() / "hub"
    return Path(env.get("XDG_CACHE_HOME") or "~/.cache").expanduser() / "huggingface" / "hub"


def model_ready(model: str) -> bool:
    """Is the model on disk: a local model directory, or a downloaded snapshot in the hub cache (model.bin present, not a dangling link)."""
    p = Path(model).expanduser()
    if p.is_absolute() or model.startswith((".", "~")):
        return (p / "model.bin").is_file()
    repo = MODELS.get(model, model if "/" in model else "")
    if not repo:
        return False
    snaps = hub_cache() / f"models--{repo.replace('/', '--')}" / "snapshots"
    try:
        return any((s / "model.bin").is_file() for s in snaps.iterdir())
    except OSError:
        return False


def engine_installed() -> bool:
    return importlib.util.find_spec("faster_whisper") is not None


def status(cfg: Any) -> tuple[bool, str]:
    """(ready, what to do if not). Cheap and import-free: no engine is loaded. The hint is shown to the owner as is."""
    if not cfg.enabled:
        return False, "Voice notes are off (voice.enabled = false in friday.toml)."
    if not engine_installed():
        return False, f"Voice notes need faster-whisper, which isn't installed. Run once on the bot's Mac: {SETUP_CMD}"
    if find_ffmpeg() is None:
        return False, "Voice notes need ffmpeg to read the recording. Run once on the bot's Mac: brew install ffmpeg"
    if not model_ready(cfg.model):
        return False, f"Voice notes need the Whisper model {cfg.model!r} downloaded once (about 0.5 GB for small). Run on the bot's Mac: {SETUP_CMD}"
    return True, ""


def worker_cmd(path: Path, cfg: Any, fmt: str) -> list[str]:
    """The worker process: this module, run by the bot's own interpreter (the venv that has the `voice` extra). `fmt` is the ffmpeg demuxer
    for the container the bytes really are (FORMATS)."""
    return [sys.executable, "-m", "friday.voice", "--worker", "--model", cfg.model, "--language", cfg.language or "",
            "--max-seconds", str(int(cfg.max_seconds)), "--ffmpeg", find_ffmpeg() or "ffmpeg", "--format", fmt, str(path)]


def container_of(path: Path) -> str | None:
    """The ffmpeg demuxer for the file, from its magic bytes (webchat.sniff_audio); None: not an audio container we take."""
    from friday.chat.webchat import sniff_audio
    try:
        with path.open("rb") as fh:
            head = fh.read(16)
    except OSError:
        return None
    return FORMATS.get(sniff_audio(head) or "")


_finishing: set = set()                         # writes still running after their caller was cancelled (each deletes its file when done)


async def finish_writes() -> None:
    """Wait until every write a cancel left running has finished and removed its file."""
    while _finishing:
        await asyncio.gather(*list(_finishing), return_exceptions=True)
        await asyncio.sleep(0)


async def write_private(path: Path, data: bytes) -> None:
    """Write `data` to a new 0600 file. If the caller is cancelled mid-write, the file is still removed once the write thread is done
    (a plain to_thread write would race the caller's `finally: unlink` and could leave the audio behind)."""
    def write() -> None:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
    job = asyncio.ensure_future(asyncio.to_thread(write))
    try:
        await asyncio.shield(job)
    except asyncio.CancelledError:
        _finishing.add(job)
        job.add_done_callback(lambda _: (path.unlink(missing_ok=True), _finishing.discard(job)))
        raise


def _worker_env() -> dict[str, str]:
    env = {k: os.environ[k] for k in ENV_PASS if k in os.environ}
    env["HF_HUB_OFFLINE"] = "1"                 # never fetch anything while a note is being transcribed
    env["HF_HUB_DISABLE_TELEMETRY"] = "1"
    return env


def _kill(proc: asyncio.subprocess.Process) -> None:
    """Stop the worker and anything it started (ffmpeg)."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass


async def transcribe(path: Path, cfg: Any, budget: float | None = None) -> Result:
    """Transcribe the audio file at `path` in a worker process. Never raises (a cancel kills the worker and propagates); the caller owns
    (and deletes) `path`. `budget`: seconds the caller can wait in all, queueing for the one-at-a-time lock included. Without the lock in
    time it answers `busy`; the worker gets what is left, and a timeout says when that was less than `voice.timeout_seconds`."""
    ready, hint = status(cfg)
    if not ready:
        return Result(False, error="off" if not cfg.enabled else "missing", detail=hint)
    fmt = container_of(path)
    if fmt is None:
        return Result(False, error="decode", detail="that is not an audio recording I can read")
    gate = _gates.setdefault(asyncio.get_running_loop(), asyncio.Semaphore(1))
    args = worker_cmd(path, cfg, fmt)
    start = time.monotonic()
    if budget is not None:
        try:
            await asyncio.wait_for(gate.acquire(), timeout=max(0.01, budget))
        except asyncio.TimeoutError:
            return Result(False, error="busy", detail="another voice note is being transcribed")
    else:
        await gate.acquire()
    try:
        limit = float(cfg.timeout_seconds)
        if budget is not None:
            limit = min(limit, budget - (time.monotonic() - start))
            if limit < 1:
                return Result(False, error="busy", detail="another voice note is being transcribed")
        t0 = time.monotonic()
        try:
            proc = await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.PIPE, env=_worker_env(),
                                                        cwd=str(Path(__file__).resolve().parent.parent),
                                                        start_new_session=True)     # its own process group: a kill takes ffmpeg too
        except OSError as e:
            return Result(False, error="failed", detail=f"couldn't start the transcriber ({type(e).__name__})")
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=limit)
        except (asyncio.TimeoutError, asyncio.CancelledError) as e:
            _kill(proc)
            await asyncio.shield(proc.wait())
            if isinstance(e, asyncio.CancelledError):
                raise
            cut = "" if limit >= cfg.timeout_seconds else f", all this request could wait (voice.timeout_seconds is {cfg.timeout_seconds} s)"
            return Result(False, error="timeout", detail=f"transcribing took longer than {limit:.0f} s{cut}")
        took = time.monotonic() - t0
    finally:
        gate.release()
    line = (out or b"").decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
    try:
        r = json.loads(line[0])
        if not isinstance(r, dict):
            raise ValueError("not an object")
    except ValueError:
        log.warning("voice worker: exit %s, no result (%s)", proc.returncode, (err or b"").decode("utf-8", "replace")[-300:].strip())
        return Result(False, error="failed", detail="the transcriber stopped without an answer")
    log.info("voice: %.1f s of audio transcribed in %.1f s (%s)", r.get("seconds") or 0, took, r.get("error") or "ok")
    if r.get("error"):
        return Result(False, error=str(r["error"]), detail=str(r.get("detail") or "")[:300], seconds=float(r.get("seconds") or 0))
    text = str(r.get("text") or "").strip()
    if not text:
        return Result(False, error="silent", detail="no words", seconds=float(r.get("seconds") or 0))
    return Result(True, text=text, language=str(r.get("language") or ""), seconds=float(r.get("seconds") or 0))


# ───────────────────────── the worker (runs in its own process) ─────────────────────────

def decode(ffmpeg: str, path: str, max_seconds: int, fmt: str) -> Any:
    """16 kHz mono float32 samples of the file, at most max_seconds + 2 s of them (past the grace: "too long", not silently cut). ffmpeg may
    only read the local file (no URLs, no playlists pulling in other files) and only with the demuxer of the container the bytes are."""
    if fmt not in FORMATS.values():
        raise ValueError(f"unsupported container {fmt!r}")
    run = subprocess.run([ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-protocol_whitelist", "file",
                          "-format_whitelist", FORMAT_WHITELIST, "-f", fmt, "-i", path, "-t", str(max_seconds + 2 * GRACE_S),
                          "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "f32le", "-"], capture_output=True, timeout=120)
    if run.returncode != 0:
        raise ValueError(run.stderr.decode("utf-8", "replace").strip()[-200:] or f"ffmpeg exit {run.returncode}")
    samples = array.array("f")                  # stdlib, so this module never needs numpy (it comes with the voice extra)
    samples.frombytes(run.stdout[: len(run.stdout) - len(run.stdout) % samples.itemsize])
    if sys.byteorder != "little":
        samples.byteswap()
    return samples


def _work(ns: argparse.Namespace) -> dict:
    try:
        audio = decode(ns.ffmpeg, ns.file, ns.max_seconds, ns.format)
    except (ValueError, OSError, subprocess.TimeoutExpired) as e:
        return {"error": "decode", "detail": f"couldn't read the recording ({type(e).__name__})"}
    seconds = round(len(audio) / SAMPLE_RATE, 2)
    if seconds > ns.max_seconds + GRACE_S:
        return {"error": "too_long", "detail": f"it's longer than {ns.max_seconds} s", "seconds": seconds}
    if seconds < 0.2:
        return {"error": "silent", "detail": "the recording is empty", "seconds": seconds}
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        return {"error": "missing", "detail": f"faster-whisper isn't installed; run {SETUP_CMD}"}
    try:
        import numpy as np                      # always there with the real faster-whisper (a stand-in in the tests may come without)
        audio = np.asarray(audio, dtype=np.float32)
    except ImportError:
        pass
    try:
        model = WhisperModel(ns.model, device="cpu", compute_type="int8", local_files_only=True)
    except Exception as e:  # noqa: BLE001  (a missing or broken model is reported, not raised)
        return {"error": "model", "detail": f"couldn't load the model {ns.model!r} ({type(e).__name__}); run {SETUP_CMD}"}
    try:
        segments, info = model.transcribe(audio, language=ns.language or None, beam_size=5, vad_filter=True,
                                          condition_on_previous_text=False)
        text = " ".join(s.text.strip() for s in segments).strip()
    except Exception as e:  # noqa: BLE001
        return {"error": "engine", "detail": f"the transcriber failed ({type(e).__name__})", "seconds": seconds}
    if not text:
        return {"error": "silent", "detail": "I couldn't make out any words", "seconds": seconds}
    return {"text": text, "language": getattr(info, "language", "") or "", "seconds": seconds}


def _setup(model: str) -> int:
    """One-time: download the model into the Hugging Face cache, then say whether voice notes are ready."""
    if importlib.util.find_spec("faster_whisper") is None:
        print("faster-whisper is not installed. Run: uv sync --frozen --extra voice", file=sys.stderr)
        return 1
    from faster_whisper.utils import download_model
    print(f"Downloading the Whisper model {model!r} (once; later runs load it from the local cache)...")
    where = download_model(model)
    print(f"Model ready at {where}")
    ff = find_ffmpeg()
    print(f"ffmpeg: {ff or 'MISSING (brew install ffmpeg)'}")
    return 0 if ff else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m friday.voice", description="Local voice-note transcription for F.R.I.D.A.Y.")
    ap.add_argument("--setup", action="store_true", help="download the configured model once and check ffmpeg")
    ap.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--file", help="transcribe this audio file and print the text")
    ap.add_argument("--model", default=None)
    ap.add_argument("--language", default=None)
    ap.add_argument("--max-seconds", type=int, default=None)
    ap.add_argument("--ffmpeg", default=None)
    ap.add_argument("--format", default="", help=argparse.SUPPRESS)
    ap.add_argument("path", nargs="?")
    ns = ap.parse_args(argv)
    if ns.worker:                               # internal: called by transcribe(); one JSON line on stdout, nothing else
        if not ns.path or not ns.model or ns.max_seconds is None or not ns.ffmpeg or not ns.format:
            ap.error("--worker needs --model, --max-seconds, --ffmpeg, --format and a path")
        ns.file = ns.path
        logging.disable(logging.CRITICAL)
        try:
            out = _work(ns)
        except Exception as e:  # noqa: BLE001
            out = {"error": "failed", "detail": type(e).__name__}
        sys.stdout.write(json.dumps(out) + "\n")
        return 0
    from friday import config                    # the owner's [voice] settings (reads friday.toml)
    cfg = config.VOICE
    model = ns.model or cfg.model
    if ns.setup:
        return _setup(model)
    if ns.file:
        from dataclasses import replace
        r = asyncio.run(transcribe(Path(ns.file), replace(cfg, model=model, language=ns.language if ns.language is not None else cfg.language)))
        print(r.text if r.ok else f"error: {r.error}: {r.detail}")
        return 0 if r.ok else 1
    ready, hint = status(cfg)
    print("voice notes: ready" if ready else f"voice notes: not ready. {hint}")
    return 0 if ready else 1


if __name__ == "__main__":
    raise SystemExit(main())
