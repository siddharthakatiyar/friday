from __future__ import annotations

import asyncio
import atexit
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_TMP = Path(tempfile.mkdtemp(prefix="friday-meeting-note-tests-")).resolve()
atexit.register(shutil.rmtree, _TMP, True)
(_TMP / "home").mkdir(mode=0o700)
(_TMP / "tmp").mkdir(mode=0o700)
os.environ.update(
    HOME=str(_TMP / "home"),
    XDG_CONFIG_HOME=str(_TMP / "home/.config"),
    TMPDIR=str(_TMP / "tmp"),
    WORKBOT_ENV_FILE=os.devnull,
    FRIDAY_CONFIG="off",
)

from friday import config, voice
from friday.db import Store
from friday.web import portal, webui

config.AUDIT_PATH = _TMP / "audit.jsonl"
config.OUTBOX_DIR = _TMP / "outbox"
config.CHAT_ARCHIVE_DIR = _TMP / "chat-archive"
config.SEND_STAGE_DIR = _TMP / "send-stage"

WEBM_SAMPLE = b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81\x01meeting-audio"


class _ForbiddenModel:
    def ready(self) -> bool:
        raise AssertionError("model must not be queried for meeting notes")

    async def complete_json(self, *args, **kwargs):
        raise AssertionError("model must not be called for meeting notes")

    async def complete(self, *args, **kwargs):
        raise AssertionError("model must not be called for meeting notes")


class _ForbiddenChat:
    max_upload = 10 * 1024 * 1024

    def feed_text(self, *args, **kwargs):
        raise AssertionError("chat feed_text must not be called")

    def feed_file(self, *args, **kwargs):
        raise AssertionError("chat feed_file must not be called")

    def feed_click(self, *args, **kwargs):
        raise AssertionError("chat feed_click must not be called")

    def stage_upload(self, *args, **kwargs):
        raise AssertionError("chat stage_upload must not be called")

    def file_path(self, *args, **kwargs):
        return None

    def sweep(self, *args, **kwargs):
        return 0


class _SyntheticBot:
    def __init__(self, root: Path) -> None:
        self.store = Store(root / "friday.db")
        self.inbox_dir = root / "inbox"
        self.tg = _ForbiddenChat()
        self.small = _ForbiddenModel()
        self.slots: dict = {}
        self.turns: list = []

    async def queue_chat(self, *args, **kwargs):
        raise AssertionError("queue_chat must not be called for meeting notes")

    async def dispatch_receipt(self, *args, **kwargs):
        raise AssertionError("dispatch_receipt must not be called for meeting notes")


async def _raw_http(
    port: int,
    method: str,
    path: str,
    *,
    body: bytes = b"",
    host: str | None = None,
    origin: str | None = None,
    sec_fetch_site: str | None = None,
    ui_header: bool = True,
    consent_header: str | None = None,
) -> tuple[int, dict[str, str], bytes]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    head = (
        f"{method} {path} HTTP/1.1\r\n"
        f"Host: {host or f'127.0.0.1:{port}'}\r\n"
        f"Content-Length: {len(body)}\r\n"
    )
    if ui_header:
        head += "X-Friday: 1\r\n"
    if origin is not None:
        head += f"Origin: {origin}\r\n"
    if sec_fetch_site is not None:
        head += f"Sec-Fetch-Site: {sec_fetch_site}\r\n"
    if consent_header is not None:
        head += f"X-Friday-Meeting-Consent: {consent_header}\r\n"
    writer.write(head.encode() + b"\r\n" + body)
    await writer.drain()
    raw = await reader.read()
    writer.close()
    try:
        await writer.wait_closed()
    except OSError:
        pass
    header_blob, _, payload = raw.partition(b"\r\n\r\n")
    lines = header_blob.decode("latin-1").split("\r\n")
    status = int(lines[0].split()[1])
    headers = {k.lower(): v for k, _, v in (line.partition(": ") for line in lines[1:]) if k}
    return status, headers, payload


def _db_counts(store: Store) -> dict[str, int]:
    tables = ("tasks", "events", "chat_log", "owner_inbox", "kv")
    return {
        table: store.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in tables
    }


class MeetingNoteRouteTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(dir=_TMP))
        self.audit_file = self.root / "audit.jsonl"
        self.prev_audit = config.AUDIT_PATH
        config.AUDIT_PATH = self.audit_file
        self.bot = _SyntheticBot(self.root)
        self.portal = portal.Portal(self.bot, port=0)
        await self.portal.start()
        self.origin = f"http://127.0.0.1:{self.portal.port}"

    async def asyncTearDown(self) -> None:
        await self.portal.stop()
        self.bot.store.db.close()
        config.AUDIT_PATH = self.prev_audit
        shutil.rmtree(self.root, ignore_errors=True)

    async def test_guard_and_method_enforcement(self) -> None:
        code, _, _ = await _raw_http(
            self.portal.port,
            "POST",
            "/api/web/meeting-note?consent=1",
            body=WEBM_SAMPLE,
            host="evil.example",
            origin="http://evil.example",
            consent_header="1",
        )
        self.assertEqual(code, 403)

        code, _, _ = await _raw_http(
            self.portal.port,
            "POST",
            "/api/web/meeting-note?consent=1",
            body=WEBM_SAMPLE,
            origin="http://other.example",
            consent_header="1",
        )
        self.assertEqual(code, 403)

        code, _, _ = await _raw_http(
            self.portal.port,
            "POST",
            "/api/web/meeting-note?consent=1",
            body=WEBM_SAMPLE,
            origin=self.origin,
            sec_fetch_site="cross-site",
            consent_header="1",
        )
        self.assertEqual(code, 403)

        code, _, _ = await _raw_http(
            self.portal.port,
            "POST",
            "/api/web/meeting-note?consent=1",
            body=WEBM_SAMPLE,
            origin=self.origin,
            ui_header=False,
            consent_header="1",
        )
        self.assertEqual(code, 403)

        code, _, _ = await _raw_http(
            self.portal.port,
            "GET",
            "/api/web/meeting-note?consent=1",
            origin=self.origin,
            consent_header="1",
        )
        self.assertEqual(code, 404)

        code, _, _ = await _raw_http(
            self.portal.port,
            "PUT",
            "/api/web/meeting-note?consent=1",
            body=WEBM_SAMPLE,
            origin=self.origin,
            consent_header="1",
        )
        self.assertEqual(code, 405)

    async def test_strict_consent_and_query_allowlist(self) -> None:
        code, _, payload = await _raw_http(
            self.portal.port,
            "POST",
            "/api/web/meeting-note?consent=1",
            body=WEBM_SAMPLE,
            origin=self.origin,
            consent_header=None,
        )
        self.assertEqual(code, 400)
        self.assertIn("consent", json.loads(payload)["error"].lower())

        code, _, _ = await _raw_http(
            self.portal.port,
            "POST",
            "/api/web/meeting-note?consent=1",
            body=WEBM_SAMPLE,
            origin=self.origin,
            consent_header="true",
        )
        self.assertEqual(code, 400)

        code, _, payload = await _raw_http(
            self.portal.port,
            "POST",
            "/api/web/meeting-note",
            body=WEBM_SAMPLE,
            origin=self.origin,
            consent_header="1",
        )
        self.assertEqual(code, 400)
        self.assertIn("consent", json.loads(payload)["error"].lower())

        code, _, _ = await _raw_http(
            self.portal.port,
            "POST",
            "/api/web/meeting-note?consent=1&consent=0",
            body=WEBM_SAMPLE,
            origin=self.origin,
            consent_header="1",
        )
        self.assertEqual(code, 400)

        code, _, _ = await _raw_http(
            self.portal.port,
            "POST",
            "/api/web/meeting-note?consent=1&task=T-1",
            body=WEBM_SAMPLE,
            origin=self.origin,
            consent_header="1",
        )
        self.assertEqual(code, 400)

        self.assertFalse(self.bot.inbox_dir.exists())

    async def test_audio_validation_size_and_backend_limits(self) -> None:
        code, _, payload = await _raw_http(
            self.portal.port,
            "POST",
            "/api/web/meeting-note?consent=1",
            body=b"",
            origin=self.origin,
            consent_header="1",
        )
        self.assertEqual(code, 400)
        self.assertIn("empty", json.loads(payload)["error"].lower())

        code, _, payload = await _raw_http(
            self.portal.port,
            "POST",
            "/api/web/meeting-note?consent=1",
            body=b"not-valid-audio-header-bytes",
            origin=self.origin,
            consent_header="1",
        )
        self.assertEqual(code, 400)
        self.assertIn("not an audio", json.loads(payload)["error"].lower())

        wide_voice = replace(config.VOICE, max_seconds=300, timeout_seconds=120, backend="faster-whisper")
        with patch.object(config, "VOICE", wide_voice):
            expected_cap = voice.max_bytes(replace(wide_voice, max_seconds=60), config.MAX_DOC_BYTES)
            oversized = WEBM_SAMPLE + (b"\x00" * (expected_cap - len(WEBM_SAMPLE) + 1))
            code, _, payload = await _raw_http(
                self.portal.port,
                "POST",
                "/api/web/meeting-note?consent=1&mime=audio/webm",
                body=oversized,
                origin=self.origin,
                consent_header="1",
            )
            self.assertEqual(code, 413)
            self.assertIn("60 s", json.loads(payload)["error"])

        remote_voice = replace(config.VOICE, backend="remote-cloud")
        with patch.object(config, "VOICE", remote_voice):
            code, _, payload = await _raw_http(
                self.portal.port,
                "POST",
                "/api/web/meeting-note?consent=1",
                body=WEBM_SAMPLE,
                origin=self.origin,
                consent_header="1",
            )
            self.assertEqual(code, 503)
            self.assertIn("faster-whisper", json.loads(payload)["error"])

        with patch.object(voice, "status", return_value=(False, "Whisper model missing locally")):
            code, _, payload = await _raw_http(
                self.portal.port,
                "POST",
                "/api/web/meeting-note?consent=1",
                body=WEBM_SAMPLE,
                origin=self.origin,
                consent_header="1",
            )
            self.assertEqual(code, 503)
            self.assertIn("Whisper model missing locally", json.loads(payload)["error"])

    async def test_local_transcription_caps_cleanup_and_zero_side_effects(self) -> None:
        before_counts = _db_counts(self.bot.store)
        seen: list[dict] = []

        async def fake_transcribe(path: Path, cfg, budget=None):
            seen.append(
                {
                    "path": path,
                    "exists": path.is_file(),
                    "mode": oct(path.stat().st_mode & 0o777),
                    "bytes": path.read_bytes(),
                    "max_seconds": cfg.max_seconds,
                    "timeout_seconds": cfg.timeout_seconds,
                    "budget": budget,
                }
            )
            return voice.Result(True, text="Action item: review Q3 metrics", language="en", seconds=12.4)

        wide_voice = replace(config.VOICE, max_seconds=300, timeout_seconds=120, backend="faster-whisper")
        with (
            patch.object(config, "VOICE", wide_voice),
            patch.object(voice, "status", return_value=(True, "")),
            patch.object(voice, "transcribe", side_effect=fake_transcribe),
        ):
            code, headers, payload = await _raw_http(
                self.portal.port,
                "POST",
                "/api/web/meeting-note?consent=1&mime=audio/webm",
                body=WEBM_SAMPLE,
                origin=self.origin,
                consent_header="1",
            )

        self.assertEqual(code, 200)
        self.assertEqual(headers.get("cache-control"), "no-store")
        body = json.loads(payload)
        self.assertEqual(
            body,
            {
                "ok": True,
                "text": "Action item: review Q3 metrics",
                "seconds": 12.4,
                "language": "en",
                "ephemeral": True,
            },
        )
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0]["exists"])
        self.assertEqual(seen[0]["mode"], "0o600")
        self.assertEqual(seen[0]["bytes"], WEBM_SAMPLE)
        self.assertEqual(seen[0]["max_seconds"], webui.MEETING_NOTE_MAX_SECONDS)
        self.assertEqual(seen[0]["timeout_seconds"], webui.MEETING_NOTE_TIMEOUT_SECONDS)
        self.assertLessEqual(seen[0]["budget"], float(webui.MEETING_NOTE_TIMEOUT_SECONDS))
        self.assertFalse(seen[0]["path"].exists())
        self.assertEqual(list(self.bot.inbox_dir.glob("meeting-note-*")), [])
        self.assertEqual(_db_counts(self.bot.store), before_counts)
        self.assertFalse(self.audit_file.exists())
        self.assertEqual(self.bot.turns, [])

    async def test_transcribe_errors_and_disconnect_cleanup(self) -> None:
        with (
            patch.object(voice, "status", return_value=(True, "")),
            patch.object(
                voice,
                "transcribe",
                return_value=voice.Result(False, error="too_long", detail="it's longer than 60 s", seconds=63.0),
            ),
        ):
            code, _, payload = await _raw_http(
                self.portal.port,
                "POST",
                "/api/web/meeting-note?consent=1",
                body=WEBM_SAMPLE,
                origin=self.origin,
                consent_header="1",
            )
            self.assertEqual(code, 413)
            self.assertIn("too long", json.loads(payload)["error"].lower())
            self.assertEqual(list(self.bot.inbox_dir.glob("meeting-note-*")), [])

        with (
            patch.object(voice, "status", return_value=(True, "")),
            patch.object(
                voice,
                "transcribe",
                return_value=voice.Result(False, error="silent", detail="no words"),
            ),
        ):
            code, _, _ = await _raw_http(
                self.portal.port,
                "POST",
                "/api/web/meeting-note?consent=1",
                body=WEBM_SAMPLE,
                origin=self.origin,
                consent_header="1",
            )
            self.assertEqual(code, 422)
            self.assertEqual(list(self.bot.inbox_dir.glob("meeting-note-*")), [])

        with (
            patch.object(voice, "status", return_value=(True, "")),
            patch.object(
                voice,
                "transcribe",
                return_value=voice.Result(False, error="busy", detail="another voice note is being transcribed"),
            ),
        ):
            code, _, _ = await _raw_http(
                self.portal.port,
                "POST",
                "/api/web/meeting-note?consent=1",
                body=WEBM_SAMPLE,
                origin=self.origin,
                consent_header="1",
            )
            self.assertEqual(code, 503)

        started = asyncio.Event()
        cancelled = asyncio.Event()
        seen_paths: list[Path] = []

        async def slow_transcribe(path: Path, cfg, budget=None):
            seen_paths.append(path)
            started.set()
            try:
                await asyncio.sleep(60)
            finally:
                cancelled.set()

        with (
            patch.object(voice, "status", return_value=(True, "")),
            patch.object(voice, "transcribe", side_effect=slow_transcribe),
        ):
            reader, writer = await asyncio.open_connection("127.0.0.1", self.portal.port)
            req = (
                f"POST /api/web/meeting-note?consent=1 HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.portal.port}\r\n"
                f"Origin: {self.origin}\r\n"
                f"X-Friday: 1\r\n"
                f"X-Friday-Meeting-Consent: 1\r\n"
                f"Content-Length: {len(WEBM_SAMPLE)}\r\n\r\n"
            ).encode() + WEBM_SAMPLE
            writer.write(req)
            await writer.drain()
            await asyncio.wait_for(started.wait(), 5)
            writer.close()
            await asyncio.wait_for(cancelled.wait(), 5)
            await asyncio.sleep(0.05)
            reader.feed_eof()

        self.assertEqual(len(seen_paths), 1)
        self.assertFalse(seen_paths[0].exists())
        self.assertEqual(list(self.bot.inbox_dir.glob("meeting-note-*")), [])
        self.assertFalse(self.audit_file.exists())


if __name__ == "__main__":
    unittest.main()
