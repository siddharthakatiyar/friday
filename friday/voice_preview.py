from __future__ import annotations

import asyncio
import json
import struct
import sys
from pathlib import Path

from friday import voice


def pcm(data: bytes) -> bytes:
    if len(data) < 44 or len(data) > 44 + 32000 * 12 or len(data) % 2:
        raise ValueError
    header = struct.unpack("<4sI8sIHHIIHH4sI", data[:44])
    if header != (b"RIFF", len(data) - 8, b"WAVEfmt ", 16, 1, 1, 16000, 32000, 2, 16, b"data", len(data) - 44):
        raise ValueError
    return data[44:]


class Captions:
    def __init__(self):
        self.process = None
        self.lock = asyncio.Lock()

    async def prepare(self, cfg):
        if self.process is not None and self.process.returncode is None:
            return
        async with self.lock:
            if self.process is None or self.process.returncode is not None:
                self.process = await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "friday.voice_preview", "tiny" if voice.model_ready("tiny") else cfg.model, cfg.language or "",
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                    cwd=str(Path(__file__).resolve().parent.parent), env=voice._worker_env(), start_new_session=True)

    async def close(self):
        proc = self.process
        if proc and proc.returncode is None:
            voice._kill(proc)
            await proc.wait()
        self.process = None

    async def read(self, audio, cfg):
        if self.lock.locked():
            return ""
        await self.prepare(cfg)
        async with self.lock:
            proc = self.process
            try:
                async with asyncio.timeout(12):
                    proc.stdin.write(struct.pack("<I", len(audio)) + audio)
                    await proc.stdin.drain()
                    return json.loads(await proc.stdout.readline())["text"]
            except (Exception, asyncio.CancelledError) as e:
                if proc and proc.returncode is None:
                    voice._kill(proc)
                    await proc.wait()
                self.process = None
                if isinstance(e, asyncio.CancelledError):
                    raise
                return ""


def worker():
    import select
    import numpy as np
    from faster_whisper import WhisperModel
    model = WhisperModel(sys.argv[1], device="cpu", compute_type="int8", local_files_only=True, cpu_threads=3)
    pipe = sys.stdin.buffer
    while select.select([pipe], [], [], 900)[0]:
        header = pipe.read(4)
        if not header:
            return
        size, = struct.unpack("<I", header)
        if not 0 < size <= 32000 * 12:
            return
        audio = np.frombuffer(pipe.read(size), dtype="<i2").astype(np.float32) / 32768
        segments, _ = model.transcribe(audio, language=sys.argv[2] or None, beam_size=1, condition_on_previous_text=False)
        print(json.dumps({"text": " ".join(s.text.strip() for s in segments).strip()[:800]}), flush=True)
        del audio, segments


if __name__ == "__main__":
    worker()
