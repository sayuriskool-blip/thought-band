import base64
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, os.path.join(HERE, "..", "..", "tools"))

from thoughtband import groq, zepp_opus  # noqa: E402
from thoughtband.server import serve  # noqa: E402
from thoughtband.store import Store, StoreError  # noqa: E402
from thoughtband.worker import Worker  # noqa: E402

# 20 ms SILK wideband packets (TOC config 9, code 0) - structurally valid Opus.
PACKETS = [bytes([0x48]) + bytes([i % 251]) * 30 for i in range(250)]  # 5.0 s
ZEPP = zepp_opus.wrap_packets(PACKETS)


def have_mac_audio():
    return shutil.which("say") and shutil.which("afconvert")


class ConverterTest(unittest.TestCase):
    def test_parse_roundtrip(self):
        packets, trailing = zepp_opus.parse_packets(ZEPP)
        self.assertEqual(packets, PACKETS)
        self.assertEqual(trailing, 0)
        self.assertAlmostEqual(zepp_opus.duration_seconds(packets), 5.0)

    def test_truncated_tail_is_dropped_not_fatal(self):
        packets, trailing = zepp_opus.parse_packets(ZEPP[:-10])
        self.assertEqual(len(packets), len(PACKETS) - 1)
        self.assertGreater(trailing, 0)
        with self.assertRaises(zepp_opus.ZeppOpusError):
            zepp_opus.parse_packets(ZEPP[:-10], strict=True)

    def test_garbage_rejected(self):
        with self.assertRaises(zepp_opus.ZeppOpusError):
            zepp_opus.parse_packets(b"\xff" * 64)

    def test_ogg_structure(self):
        ogg = zepp_opus.to_ogg(PACKETS)
        self.assertTrue(ogg.startswith(b"OggS"))
        # last page carries end-of-stream flag and final granule = 5 s at 48 kHz
        last = ogg.rfind(b"OggS")
        flags, granule = ogg[last + 5], struct.unpack_from("<q", ogg, last + 6)[0]
        self.assertEqual(flags & 0x04, 0x04)
        self.assertEqual(granule, 240000)

    @unittest.skipUnless(have_mac_audio(), "needs macOS say/afconvert")
    def test_real_speech_decodes_with_coreaudio(self):
        import make_test_recording
        d = tempfile.mkdtemp()
        try:
            src = os.path.join(d, "t.opus")
            make_test_recording.make("Testing one two three.", src)
            ogg, dur, _ = zepp_opus.convert(open(src, "rb").read())
            open(os.path.join(d, "t.ogg"), "wb").write(ogg)
            subprocess.run(["afconvert", "-f", "WAVE", "-d", "LEI16@16000",
                            os.path.join(d, "t.ogg"), os.path.join(d, "t.wav")], check=True)
            self.assertGreater(os.path.getsize(os.path.join(d, "t.wav")), 16000)
            self.assertGreater(dur, 0.5)
        finally:
            shutil.rmtree(d)


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.store = Store(self.dir)
        self.meta = {"utcMs": 1765619000000, "tzMin": -480, "endUtcMs": 1765619005000}

    def tearDown(self):
        shutil.rmtree(self.dir)

    def upload(self, rid, data, chunk=4096, crc=True):
        total = (len(data) + chunk - 1) // chunk
        for i in range(total):
            self.store.put_chunk(rid, i, total, data[i * chunk:(i + 1) * chunk])
        return self.store.commit(rid, total, len(data), zlib.crc32(data) if crc else None, self.meta)

    def test_commit_then_retry_is_idempotent(self):
        a = self.upload("tb-1", ZEPP)
        self.assertTrue(a["ok"])
        self.assertFalse(a["already_committed"])
        b = self.upload("tb-1", ZEPP)  # ack was lost, watch sends everything again
        self.assertTrue(b["already_committed"])
        self.assertEqual(len(self.store.list()), 1)
        row = self.store.get("tb-1")
        self.assertEqual(row["local_start"], "2025-12-13T01:43:20-08:00")
        self.assertEqual(row["status"], "received")
        self.assertAlmostEqual(row["duration_s"], 5.0)
        self.assertEqual(self.store.raw_bytes(row), ZEPP)

    def test_missing_chunk_not_acked(self):
        self.store.put_chunk("tb-2", 0, 2, ZEPP[:100])
        with self.assertRaises(StoreError) as e:
            self.store.commit("tb-2", 2, len(ZEPP), None, self.meta)
        self.assertEqual(e.exception.code, "MISSING_CHUNKS")
        self.assertIsNone(self.store.get("tb-2"))

    def test_size_and_crc_checked(self):
        self.store.put_chunk("tb-3", 0, 1, ZEPP)
        with self.assertRaises(StoreError) as e:
            self.store.commit("tb-3", 1, len(ZEPP) + 1, None, self.meta)
        self.assertEqual(e.exception.code, "SIZE_MISMATCH")
        with self.assertRaises(StoreError) as e:
            self.store.commit("tb-3", 1, len(ZEPP), 12345, self.meta)
        self.assertEqual(e.exception.code, "CRC_MISMATCH")
        self.assertIsNone(self.store.get("tb-3"))

    def test_same_audio_new_rid_marked_duplicate(self):
        self.upload("tb-4", ZEPP)
        self.upload("tb-5", ZEPP)
        self.assertEqual(self.store.get("tb-5")["status"], "duplicate")
        self.assertEqual(len(self.store.due_for_transcription()), 1)

    def test_bad_rid_rejected(self):
        with self.assertRaises(StoreError):
            self.store.put_chunk("../etc", 0, 1, b"x")

    def test_retry_backoff(self):
        self.upload("tb-6", ZEPP)
        self.store.mark_failed("tb-6", "HTTP 500")
        self.assertEqual(self.store.due_for_transcription(), [])
        self.store.retry("tb-6")
        self.assertEqual(len(self.store.due_for_transcription()), 1)


class HttpTest(unittest.TestCase):
    TOKEN = "test-token"
    READ = "read-token"

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.store = Store(self.dir)
        self.worker = Worker(self.store, {"groq_model": "whisper-large-v3", "publish_delay_s": 0})
        self.httpd = serve(self.store, self.TOKEN, self.READ, "127.0.0.1", 0, self.worker)
        self.base = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self._orig = (groq.transcribe, groq.api_key)
        groq.api_key = lambda: "fake"
        groq.transcribe = lambda ogg, **kw: {
            "text": " I had coffee at nine.", "segments": [{"start": 0, "end": 1.5, "text": " I had coffee at nine."}]}

    def tearDown(self):
        groq.transcribe, groq.api_key = self._orig
        self.httpd.shutdown()
        self.httpd.server_close()
        shutil.rmtree(self.dir)

    def post(self, path, obj, token=TOKEN):
        req = urllib.request.Request(self.base + path, data=json.dumps(obj).encode(), method="POST",
                                     headers={"Content-Type": "application/json",
                                              "Authorization": "Bearer " + token})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_watch_protocol_end_to_end(self):
        import simulate_watch
        meta = {"utcMs": 1765619000000, "tzMin": -480, "local": "2025-12-13T01:43:20", "source": "bip6"}
        res = simulate_watch.upload(self.base, self.TOKEN, "tb-1765619000000", ZEPP, meta, chunk=3000)
        self.assertTrue(res["ok"])
        self.assertEqual(res["bytes"], len(ZEPP))
        self.assertEqual(self.worker.run_once(), 1)
        row = self.store.get("tb-1765619000000")
        self.assertEqual(row["status"], "transcribed")
        entry = os.path.join(self.dir, "journal", "entries", "2025-12-13", "tb-1765619000000.json")
        with open(entry) as f:
            data = json.load(f)
        self.assertEqual(data["text"], "I had coffee at nine.")
        self.assertEqual(data["recorded_at_utc"], "2025-12-13T09:43:20+00:00")
        self.assertEqual(data["recorded_at_local"], "2025-12-13T01:43:20")
        # entries API and viewer
        req = urllib.request.Request(self.base + "/v1/entries", headers={"Authorization": "Bearer " + self.TOKEN})
        with self.assertRaises(urllib.error.HTTPError) as e:  # upload token cannot read
            urllib.request.urlopen(req)
        self.assertEqual(e.exception.code, 401)
        req = urllib.request.Request(self.base + "/v1/entries", headers={"Authorization": "Bearer " + self.READ})
        entries = json.loads(urllib.request.urlopen(req).read())["entries"]
        self.assertEqual(entries[0]["id"], "tb-1765619000000")
        basic = base64.b64encode(b"me:" + self.READ.encode()).decode()
        page = urllib.request.urlopen(urllib.request.Request(
            self.base + "/", headers={"Authorization": "Basic " + basic})).read().decode()
        self.assertIn("I had coffee at nine.", page)

    def test_auth_required(self):
        code, body = self.post("/v1/chunk", {"rid": "x", "idx": 0, "total": 1, "data": ""}, token="wrong")
        self.assertEqual(code, 401)

    def test_dudu_compatible_upload(self):
        body = {"fileName": "record_20261213_094105.opus", "data": base64.b64encode(ZEPP).decode(),
                "language": "en", "apiKey": self.TOKEN}
        code, res = self.post("/upload", body, token="none")
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        code, res = self.post("/upload", body, token="none")
        self.assertTrue(res["already_committed"])
        row = self.store.get("dudu-20261213_094105")
        self.assertEqual(row["local_start"], "2026-12-13T09:41:05")

    def test_transcription_failure_keeps_recording(self):
        def boom(ogg, **kw):
            raise groq.TranscriptionError("HTTP 503: busy")
        groq.transcribe = boom
        import simulate_watch
        simulate_watch.upload(self.base, self.TOKEN, "tb-9", ZEPP, {"utcMs": 1, "tzMin": 0}, chunk=4096)
        self.worker.run_once()
        row = self.store.get("tb-9")
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["attempts"], 1)
        self.assertEqual(self.store.raw_bytes(row), ZEPP)


if __name__ == "__main__":
    unittest.main()
