from __future__ import annotations

import asyncio
import io
import json
import os
from pathlib import Path
import struct
import sys
import wave

ROOT = Path.home() / ".local/share/friday/voice-kokoro"
PYTHON = ROOT / "venv/bin/python"
MODEL = ROOT / "kokoro-v1.0.int8.onnx"
VOICES = ROOT / "voices-v1.0.bin"


def available():
    return all(path.is_file() for path in (PYTHON, MODEL, VOICES))


class Speaker:
    def __init__(self):
        self.proc = None
        self.lock = asyncio.Lock()

    async def close(self):
        proc, self.proc = self.proc, None
        if proc and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()

    async def speak(self, text):
        if not available():
            return None
        try:
            await asyncio.wait_for(self.lock.acquire(), 2)
        except TimeoutError:
            return None
        try:
            async with asyncio.timeout(20):
                if self.proc is None or self.proc.returncode is not None:
                    self.proc = await asyncio.create_subprocess_exec(
                        str(PYTHON), "-IB", str(Path(__file__).resolve()), cwd=ROOT,
                        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                        env={"HOME": str(Path.home()), "PATH": os.defpath, "OMP_NUM_THREADS": "3"})
                proc = self.proc
                proc.stdin.write(json.dumps(text).encode() + b"\n")
                await proc.stdin.drain()
                size, = struct.unpack("<I", await proc.stdout.readexactly(4))
                if not 44 < size <= 4000000:
                    raise ValueError
                return await proc.stdout.readexactly(size)
        except (Exception, asyncio.CancelledError) as exc:
            await self.close()
            if isinstance(exc, asyncio.CancelledError):
                raise
            return None
        finally:
            self.lock.release()


def worker():
    import select
    import numpy as np
    from kokoro_onnx import Kokoro
    engine = Kokoro(str(MODEL), str(VOICES))
    style = engine.get_voice_style("af_bella") * .65 + engine.get_voice_style("af_sarah") * .35
    while select.select([sys.stdin], [], [], 900)[0]:
        line = sys.stdin.readline()
        if not line:
            break
        samples, rate = engine.create(json.loads(line), voice=style, speed=.98, lang="en-us",
                                      sentence_pause=.29, clause_pause=.13)
        audio = io.BytesIO()
        with wave.open(audio, "wb") as out:
            out.setparams((1, 2, rate, 0, "NONE", ""))
            out.writeframes((np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes())
        data = audio.getvalue()
        sys.stdout.buffer.write(struct.pack("<I", len(data)) + data)
        sys.stdout.buffer.flush()
        del samples, data, audio, line


if __name__ == "__main__":
    worker()
