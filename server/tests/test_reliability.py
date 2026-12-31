"""One test per defect found in the December 2026 audit. Everything stays inside temporary folders."""
import base64
import contextlib
import errno
import http.client
import io
import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import zlib
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path[:0] = [os.path.join(ROOT, "server"), os.path.join(ROOT, "tools")]

from thoughtband import groq, server, store as store_mod, worker as worker_mod, zepp_opus  # noqa: E402
from thoughtband.store import Store, StoreError  # noqa: E402
from thoughtband.worker import Worker  # noqa: E402


def audio(n=100, seed=0):
    return zepp_opus.wrap_packets([bytes([0x48, seed % 251, i % 251]) + bytes(30) for i in range(n)])


META = {"utcMs": 1765619000000, "tzMin": -480}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(self.remove_tmp)
        self.dir = os.path.join(self.tmp, "a", "b", "data")  # room for "../.." to stay in tmp
        self.store = Store(self.dir)

    def remove_tmp(self):
        for d, _, files in os.walk(self.tmp):  # git makes its files read-only, which Windows will not delete
            for f in files:
                os.chmod(os.path.join(d, f), 0o600)
        shutil.rmtree(self.tmp)

    def upload(self, rid, data, meta=META, chunk=4096, crc=True, store=None):
        s = store or self.store
        total = (len(data) + chunk - 1) // chunk
        sent = True
        for i in range(total):
            r = s.put_chunk(rid, i, total, data[i * chunk:(i + 1) * chunk])
            if r.get("already_committed"):
                sent = False
                break
        return s.commit(rid, total, len(data), zlib.crc32(data) if crc and sent else None, meta)

    def files_outside(self):
        root = os.path.realpath(self.dir)
        return [os.path.join(d, f) for d, _, fs in os.walk(self.tmp) for f in fs
                if not os.path.realpath(d).startswith(root)]

    def db(self, sql, *args):
        c = sqlite3.connect(os.path.join(self.dir, "thoughtband.sqlite3"))
        try:
            with c:
                return c.execute(sql, args).fetchall()
        finally:
            c.close()


class PathTest(Base):
    def test_dot_ids_cannot_wipe_the_data_folder(self):
        self.upload("tb-1", audio())
        for rid in ("..", ".", "...", "a.", ".hidden", "-x", "tb-1\n", "a/b", "a\\b", "nul", "COM1.x", "", None, 5):
            with self.assertRaises(StoreError, msg=repr(rid)):
                self.store.put_chunk(rid, 0, 1, audio(seed=1))
            with self.assertRaises(StoreError, msg=repr(rid)):
                self.store.commit(rid, 1, len(audio()), None, META)
        self.assertEqual(self.store.raw_bytes(self.store.get("tb-1")), audio())

    def test_local_time_cannot_choose_the_folder(self):
        bad = ["../../../evil", "/abs/olute", "C:\\x\\y", "..\\..\\..\\evil", "2025-12-13", 7, ["x"], {"a": 1},
               "2025-99-99T00:00:00", "2025-12-13T01:43:20/../../x"]
        for i, local in enumerate(bad):
            self.assertTrue(self.upload("tb-%d" % i, audio(seed=i), dict(META, local=local))["ok"], local)
            row = self.store.get("tb-%d" % i)
            self.assertEqual(row["local_start"], "2025-12-13T01:43:20-08:00")
            self.store.export_entry(row)
        self.assertEqual(self.files_outside(), [])
        self.assertEqual(os.listdir(os.path.join(self.dir, "journal", "entries")), ["2025-12-13"])

    def test_old_row_with_bad_local_time_is_exported_inside(self):
        self.upload("tb-1", audio())
        self.db("UPDATE recordings SET local_start='../../../evil'")
        self.store.export_entry(self.store.get("tb-1"))
        self.assertEqual(self.files_outside(), [])

    def test_ids_differing_only_in_case_do_not_share_a_file(self):
        self.upload("tb-1", audio(seed=1))
        self.upload("TB-1", audio(seed=2))
        self.assertEqual(self.store.raw_bytes(self.store.get("tb-1")), audio(seed=1))
        self.assertEqual({r["bytes"] for r in self.store.list()}, {len(audio())})
        self.assertEqual(len(self.store.list()), 2)

    def test_stored_path_works_on_both_systems(self):
        self.upload("tb-1", audio())
        self.assertEqual(self.store.get("tb-1")["raw_path"], "2025/12/tb-1.zopus")
        self.db("UPDATE recordings SET raw_path=?", "2025\\12\\tb-1.zopus")
        self.assertEqual(self.store.raw_bytes(self.store.get("tb-1")), audio())


class DurabilityTest(Base):
    def test_files_are_closed_after_use(self):
        c = self.store._conn()
        with c as conn:
            conn.execute("SELECT 1")
        with self.assertRaises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")

    def test_full_sync_is_used_where_it_exists(self):
        calls = []
        fake = mock.Mock(F_FULLFSYNC=51, fcntl=lambda fd, op: calls.append(op))
        with mock.patch.object(store_mod, "fcntl", fake, create=True):
            store_mod._fsync_write(os.path.join(self.dir, "x"), b"1")
        self.assertIn(51, calls)

    def test_empty_recording_is_never_confirmed(self):
        for total in (0, 1):
            with self.assertRaises(StoreError) as e:
                self.store.commit("tb-1", total, 0, 0, META)
            self.assertEqual(e.exception.code, "EMPTY_AUDIO")
        self.assertIsNone(self.store.get("tb-1"))

    def test_absurd_chunk_count_is_refused_quickly(self):
        t = time.time()
        with self.assertRaises(StoreError):
            self.store.commit("tb-1", 3_000_000, 10, None, META)
        self.assertLess(time.time() - t, 2)

    def test_missing_audio_is_taken_again_instead_of_confirmed(self):
        for damage in (os.remove, lambda p: open(p, "wb").close()):
            data = audio(seed=3)
            self.upload("tb-1", data)
            damage(os.path.join(self.dir, "audio", "2025", "12", "tb-1.zopus"))
            self.assertTrue(self.upload("tb-1", data)["ok"])
            self.assertEqual(self.store.raw_bytes(self.store.get("tb-1")), data)

    def test_commit_alone_does_not_confirm_missing_audio(self):
        self.upload("tb-1", audio())
        os.remove(os.path.join(self.dir, "audio", "2025", "12", "tb-1.zopus"))
        with self.assertRaises(StoreError) as e:
            self.store.commit("tb-1", 1, len(audio()), None, META)
        self.assertEqual(e.exception.code, "MISSING_CHUNKS")

    def test_grown_file_under_a_stored_id_is_kept_at_the_next_sync(self):
        a, b = audio(100), audio(150)
        self.upload("tb-1", a)
        with self.assertRaises(StoreError) as e:
            self.upload("tb-1", b)
        self.assertEqual(e.exception.code, "RID_CONFLICT")
        r = self.upload("tb-1", b)
        self.assertEqual((r["ok"], r["rid"], r["bytes"]), (True, "tb-1", len(b)))
        self.assertTrue(self.upload("tb-1", b)["already_committed"])  # that ack was lost as well
        self.assertEqual(sorted(self.store.raw_bytes(x) for x in self.store.list()), sorted([a, b]))

    def test_same_size_other_content_is_not_confirmed(self):
        self.upload("tb-1", audio(seed=1))
        with self.assertRaises(StoreError):
            self.store.commit("tb-1", 1, len(audio()), zlib.crc32(audio(seed=2)), META)

    def test_disk_full_is_not_confirmed_and_leaves_no_debris(self):
        with mock.patch.object(store_mod.os, "fsync", side_effect=OSError(errno.ENOSPC, "full")), \
                mock.patch.object(store_mod, "fcntl", None, create=True):
            with self.assertRaises(OSError):
                self.store.put_chunk("tb-1", 0, 1, audio())
        self.assertEqual(os.listdir(os.path.join(self.dir, "incoming", "tb-1")), [])
        self.assertTrue(self.upload("tb-1", audio())["ok"])

    def test_uploads_stop_before_the_disk_is_completely_full(self):
        with mock.patch.object(store_mod.shutil, "disk_usage", return_value=mock.Mock(free=1000)):
            with self.assertRaises(OSError):
                self.store.put_chunk("tb-1", 0, 1, audio())

    def test_same_chunk_twice_at_the_same_time(self):
        errors, data = [], os.urandom(200_000)

        def send():
            try:
                for _ in range(5):
                    self.store.put_chunk("tb-1", 0, 1, data)
            except Exception as e:
                errors.append(e)
        threads = [threading.Thread(target=send) for _ in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(errors, [])
        self.assertEqual(os.listdir(os.path.join(self.dir, "incoming", "tb-1")), ["000000.part"])

    def test_same_commit_twice_at_the_same_time(self):
        data, got = audio(), []
        self.store.put_chunk("tb-1", 0, 1, data)
        threads = [threading.Thread(target=lambda: got.append(
            self.store.commit("tb-1", 1, len(data), zlib.crc32(data), META))) for _ in range(6)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sorted(r["already_committed"] for r in got), [False] + [True] * 5)
        self.assertEqual(len(self.store.list()), 1)


class StartupTest(Base):
    def test_crash_between_audio_file_and_database(self):
        with mock.patch.object(self.store, "_insert", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.upload("tb-1", audio(), dict(META, note="kept"))
        s = Store(self.dir)
        self.assertEqual(s.reconcile()["adopted"], 1)
        row = s.get("tb-1")
        self.assertEqual((row["local_start"], row["status"]), ("2025-12-13T01:43:20-08:00", "received"))
        self.assertEqual(json.loads(row["meta_json"])["note"], "kept")
        self.assertTrue(self.upload("tb-1", audio(), store=s)["already_committed"])
        self.assertEqual(s.reconcile(), {"adopted": 0, "missing": 0})

    def test_lost_database_is_rebuilt_from_the_audio(self):
        self.upload("tb-1", audio(seed=1))
        self.upload("tb-2", audio(seed=2))
        for n in os.listdir(self.dir):
            if n.startswith("thoughtband.sqlite3"):
                os.remove(os.path.join(self.dir, n))
        s = Store(self.dir)
        self.assertEqual(s.reconcile()["adopted"], 2)
        self.assertEqual(s.raw_bytes(s.get("tb-2")), audio(seed=2))

    def test_audio_from_version_01_without_sidecar(self):
        d = os.path.join(self.dir, "audio", "2025", "12")
        os.makedirs(d)
        with open(os.path.join(d, "tb-1765619000000.zopus"), "wb") as f:
            f.write(audio())
        self.assertEqual(self.store.reconcile()["adopted"], 1)
        self.assertEqual(self.store.get("tb-1765619000000")["started_utc_ms"], 1765619000000)

    def test_missing_audio_is_reported(self):
        self.upload("tb-1", audio())
        os.remove(os.path.join(self.dir, "audio", "2025", "12", "tb-1.zopus"))
        with self.assertLogs("thoughtband.store", "ERROR"):
            self.assertEqual(self.store.reconcile()["missing"], 1)

    def test_database_from_version_01_is_upgraded(self):
        d = os.path.join(self.tmp, "old")
        os.makedirs(d)
        c = sqlite3.connect(os.path.join(d, "thoughtband.sqlite3"))
        c.executescript(store_mod.SCHEMA.replace("exported_at TEXT,\n  change_seq INTEGER", "exported_at TEXT"))
        c.execute("INSERT INTO recordings (rid,source,bytes,sha256,raw_path,received_at,status,attempts) "
                  "VALUES ('tb-1','bip6',5,'x','2025/12/tb-1.zopus','2025-12-13T09:43:20+00:00','failed',10)")
        c.commit()
        c.close()
        s = Store(d)
        self.assertEqual(s.get("tb-1")["change_seq"], 1)
        self.assertEqual(len(s.due_for_transcription()), 1)  # was abandoned after 10 attempts


class TimeTest(Base):
    def test_nonsense_times_do_not_block_the_recording(self):
        metas = [{"utcMs": 10 ** 30}, {"utcMs": -5 * 10 ** 9, "tzMin": -480}, {"utcMs": float("inf")},
                 {"utcMs": 10 ** 17, "tzMin": 0}, {"utcMs": 1765619000000, "tzMin": 999999}, {"tzMin": "x"}]
        for i, m in enumerate(metas):
            self.assertTrue(self.upload("tb-%d" % i, audio(seed=i), m)["ok"], m)
            self.store.entry_json(self.store.get("tb-%d" % i))

    def test_without_metadata_the_local_day_is_used(self):
        for hour in range(0, 24, 3):
            ms = 1765584000000 + hour * 3600000
            self.upload("tb-%d" % ms, audio(seed=hour), {"utcMs": ms})
            row = self.store.get("tb-%d" % ms)
            self.assertEqual(row["local_start"][:10], time.strftime("%Y-%m-%d", time.localtime(ms / 1000)))

    def test_recording_over_midnight_belongs_to_the_day_it_started(self):
        ms = 1765612790000  # 2025-12-13T07:59:50Z = 23:59:50 on the 12th at UTC-8
        self.upload("tb-1", audio(1000), {"utcMs": ms, "tzMin": -480, "endUtcMs": ms + 20000})
        path = self.store.export_entry(self.store.get("tb-1"))
        self.assertEqual(os.path.basename(os.path.dirname(path)), "2025-12-12")


class OpusTest(unittest.TestCase):
    def test_empty_frame_does_not_drop_the_rest(self):
        a, b = audio(50), audio(70, seed=1)
        packets, trailing = zepp_opus.parse_packets(a + bytes(8) + b)
        self.assertEqual((len(packets), trailing), (120, 0))
        self.assertEqual(zepp_opus.parse_packets(a + bytes(800))[1], 800)
        with self.assertRaises(zepp_opus.ZeppOpusError):
            zepp_opus.parse_packets(bytes(800))

    def test_split_loses_nothing_and_cuts_in_pauses(self):
        packets = [bytes([0x48]) + os.urandom(3 if i % 1000 < 60 else 60) for i in range(9500)]  # 190 s
        pieces = zepp_opus.split(packets, 80, 10 ** 9)
        self.assertEqual([p for piece in pieces for p in piece], packets)
        self.assertTrue(all(zepp_opus.duration_seconds(p) <= 80 for p in pieces))
        for p in pieces[:-1]:
            self.assertEqual(len(p[-1]), 4)
        self.assertEqual(zepp_opus.split(packets, 1000, 10 ** 9), [packets])
        self.assertTrue(all(sum(map(len, p)) <= 50000 for p in zepp_opus.split(packets, 1000, 50000)))


class WorkerTest(Base):
    def setUp(self):
        super().setUp()
        self.worker = Worker(self.store, {"publish_delay_s": 0})
        self.calls = []
        for name, value in (("api_key", lambda: "k"), ("transcribe", self.transcribe)):
            p = mock.patch.object(groq, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.error = None

    def transcribe(self, ogg, **kw):
        self.calls.append(ogg)
        if self.error:
            raise self.error
        return {"text": " secret words", "segments": [{"start": 0, "end": 1, "text": " secret words"}], "duration": 1}

    def entry(self, rid):
        with open(os.path.join(self.dir, "journal", "entries", "2025-12-13", rid + ".json"), encoding="utf-8") as f:
            return json.load(f)

    def test_missing_audio_does_not_block_the_others(self):
        self.upload("tb-1", audio(seed=1), dict(META, utcMs=META["utcMs"] - 1000))
        self.upload("tb-2", audio(seed=2))
        os.remove(os.path.join(self.dir, "audio", "2025", "12", "tb-1.zopus"))
        self.worker.run_once()
        self.assertEqual(self.store.get("tb-1")["status"], "failed")
        self.assertEqual(self.store.get("tb-2")["status"], "transcribed")

    def test_failed_export_is_retried(self):
        self.upload("tb-1", audio())
        with mock.patch.object(self.store, "export_entry", side_effect=OSError("disk")):
            with contextlib.suppress(OSError):
                self.worker.run_once()
        self.assertEqual(self.store.get("tb-1")["status"], "transcribed")
        self.worker.run_once()
        self.assertEqual(self.entry("tb-1")["text"], "secret words")
        self.assertEqual(len(self.calls), 1)

    def test_temporary_errors_never_give_up(self):
        self.upload("tb-1", audio())
        for _ in range(40):
            self.store.mark_failed("tb-1", "HTTP 503")
        self.assertLessEqual(self.store.get("tb-1")["next_attempt_at"] - time.time(), 6 * 3600 + 1)
        self.db("UPDATE recordings SET next_attempt_at=0")
        self.assertEqual(len(self.store.due_for_transcription()), 1)

    def test_refused_request_is_not_repeated_every_30_seconds(self):
        self.upload("tb-1", audio())
        self.error = groq.TranscriptionError("HTTP 400: no", retryable=False)
        delays = []
        for _ in range(12):
            self.db("UPDATE recordings SET next_attempt_at=0")
            self.worker._paused_until = 0
            self.worker.run_once()
            delays.append(self.store.get("tb-1")["next_attempt_at"] - time.time())
        self.assertGreater(delays[-1], 5 * 3600)

    def test_bad_key_pauses_all_until_the_key_changes(self):
        for i in range(3):
            self.upload("tb-%d" % i, audio(seed=i))
        self.error = groq.TranscriptionError("HTTP 401: bad key", retryable=False, pause=600)
        self.worker.run_once()
        self.worker.run_once()
        self.assertEqual(len(self.calls), 1)
        self.error = None
        with mock.patch.object(groq, "api_key", lambda: "new"):
            self.worker.run_once()
        self.assertEqual(self.store.counts().get("transcribed"), 2)

    def test_rate_limit_keeps_finished_pieces_of_a_long_recording(self):
        self.upload("tb-1", audio(200), chunk=100000)
        with mock.patch.object(groq, "MAX_SECONDS", 1.5):
            original = self.transcribe

            def limited(ogg, **kw):
                if len(self.calls) == 1 and not self.error:
                    self.error = groq.TranscriptionError("HTTP 429", pause=0.01, count_attempt=False)
                return original(ogg, **kw)
            with mock.patch.object(groq, "transcribe", limited):
                self.worker.run_once()
            self.assertEqual(self.store.get("tb-1")["attempts"], 0)
            self.assertEqual(self.store.get("tb-1")["status"], "failed")
            self.error = None
            time.sleep(0.05)
            self.worker.run_once()
        row = self.store.get("tb-1")
        self.assertEqual(row["status"], "transcribed")
        result = json.loads(row["transcript_json"])
        self.assertEqual(len(self.calls), result["pieces"] + 1)
        self.assertEqual(row["transcript"], " ".join(["secret words"] * result["pieces"]))
        self.assertGreater(result["segments"][-1]["start"], 1)

    def test_words_are_not_logged(self):
        self.upload("tb-1", audio())
        with self.assertLogs("thoughtband", "INFO") as logs:
            self.worker.run_once()
        self.assertNotIn("secret", "".join(logs.output))

    def test_key_is_not_looked_up_when_there_is_nothing_to_do(self):
        with mock.patch.object(groq, "api_key", side_effect=AssertionError("looked up")):
            self.worker.run_once()

    def test_partial_ogg_is_replaced(self):
        self.upload("tb-1", audio())
        p = os.path.join(self.dir, "audio", "2025", "12", "tb-1.ogg")
        open(p, "wb").close()
        self.worker.run_once()
        with open(p, "rb") as f:
            self.assertEqual(f.read(), self.calls[0])

    def test_thread_can_be_joined(self):
        self.worker.start()
        self.worker.stop()
        self.worker.join(5)
        self.assertFalse(self.worker.is_alive())
        self.assertNotIsInstance(vars(self.worker).get("_stop"), threading.Event)  # hides Thread._stop on Python < 3.13

    def test_doubtful_text_is_marked_not_removed(self):
        self.upload("tb-1", audio())
        with mock.patch.object(groq, "transcribe", lambda ogg, **kw: {"text": " Thank you.", "segments": [
                {"start": 0, "end": 2, "text": " Thank you.", "no_speech_prob": 0.93}]}):
            self.worker.run_once()
        e = self.entry("tb-1")
        self.assertEqual((e["text"], e["maybe_not_speech"], e["no_speech_detected"]), ("Thank you.", True, False))

    @unittest.skipUnless(shutil.which("git"), "needs git")
    def test_failed_push_is_retried_after_a_restart(self):
        def git(*a):
            subprocess.run(["git", "-C", self.store.journal] + list(a), check=True, capture_output=True)
        git("init", "-q")
        git("config", "user.email", "t@example.invalid")
        git("config", "user.name", "t")
        remote = os.path.join(self.tmp, "remote.git")
        git("remote", "add", "origin", remote)
        git("config", "push.default", "current")
        self.upload("tb-1", audio())
        self.worker.run_once()  # the remote does not exist yet
        subprocess.run(["git", "init", "-q", "--bare", remote], check=True, capture_output=True)
        Worker(self.store, {"publish_delay_s": 0}).run_once()
        out = subprocess.run(["git", "-C", remote, "log", "--all", "--oneline"], capture_output=True, text=True).stdout
        self.assertEqual(len(out.splitlines()), 1)


class GroqTest(unittest.TestCase):
    def call(self, effect, key="gsk_x"):
        with mock.patch.object(groq.urllib.request, "urlopen", side_effect=effect):
            with self.assertRaises(groq.TranscriptionError) as e:
                groq.transcribe(b"x", "whisper-large-v3", key=key)
        return e.exception

    def http(self, code, headers=None):
        msg = http.client.HTTPMessage()
        for k, v in (headers or {}).items():
            msg[k] = v
        return urllib.error.HTTPError(groq.URL, code, "x", msg, io.BytesIO(b"{}"))

    def test_error_kinds(self):
        e = self.call(self.http(429, {"retry-after": "1234"}))
        self.assertEqual((e.retryable, e.pause, e.count_attempt), (True, 1234, False))
        self.assertGreater(self.call(self.http(429)).pause, 0)
        e = self.call(self.http(401))
        self.assertEqual((e.retryable, e.pause), (False, 600))
        for code, retry in ((400, False), (413, False), (498, True), (500, True), (503, True)):
            self.assertEqual(self.call(self.http(code)).retryable, retry, code)

    def test_broken_answers_are_errors(self):
        self.assertTrue(self.call(http.client.IncompleteRead(b"")).retryable)
        for body in (b"[]", b"{}", b'{"text": null}', b"<html>"):
            self.assertIn("NETWORK", str(self.call([contextlib.closing(io.BytesIO(body))])))

    def test_key_never_appears_in_an_error(self):
        with self.assertRaises(groq.TranscriptionError) as e:
            groq.transcribe(b"x", "m", key="gsk_top\nsecret")
        self.assertNotIn("secret", str(e.exception))


@unittest.skipUnless(sys.platform == "win32", "Windows only")
class WindowsKeyTest(unittest.TestCase):
    def test_saved_encrypted_and_private(self):
        from thoughtband import winkey
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"TB_DATA_DIR": d}):
            os.environ.pop("GROQ_API_KEY", None)
            self.assertIsNone(groq.api_key())
            r = subprocess.run([sys.executable, os.path.join(ROOT, "server", "tb.py"), "init"], capture_output=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            r = subprocess.run([sys.executable, os.path.join(ROOT, "server", "tb.py"), "set-key"],
                               input="gsk_test123\n", capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertNotIn("gsk_test123", r.stdout + r.stderr)
            self.assertEqual(groq.api_key(), "gsk_test123")
            with open(winkey.path(), "rb") as f:
                self.assertNotIn(b"gsk_test123", f.read())
            acl = subprocess.run(["icacls", winkey.path()], capture_output=True, text=True).stdout
            self.assertNotIn("Users", acl.replace(d, "").replace("\\Users\\", ""))


class HttpBase(Base):
    UP, READ = "u" * 30, "r" * 30
    upload_only = False

    def setUp(self):
        super().setUp()
        args = {"upload_only": True} if self.upload_only else {}
        self.httpd = server.serve(self.store, self.UP, self.READ, "127.0.0.1", 0, **args)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def call(self, method, path, body=None, token=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        h = dict(headers or {})
        if token:
            h["Authorization"] = "Bearer " + token
        try:
            c.request(method, path, body=json.dumps(body) if isinstance(body, dict) else body, headers=h)
            r = c.getresponse()
            data = r.read()
            try:
                return r.status, json.loads(data)
            except ValueError:
                return r.status, data
        finally:
            c.close()

    def send_recording(self, rid, data, token):
        code, r = self.call("POST", "/v1/chunk", {"rid": rid, "idx": 0, "total": 1,
                                                  "data": base64.b64encode(data).decode()}, token)
        if code != 200:
            return code, r
        return self.call("POST", "/v1/commit", {"rid": rid, "total": 1, "size": len(data),
                                                "crc32": zlib.crc32(data), "meta": META}, token)


class ServerTest(HttpBase):
    def test_token_is_checked_before_the_body_is_read(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as s:
            s.sendall(b"POST /v1/chunk HTTP/1.1\r\nContent-Length: 60000000\r\nAuthorization: Bearer no\r\n\r\n")
            self.assertIn(b"401", s.recv(100))

    def test_upload_with_key_in_body_has_a_small_limit(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as s:
            s.sendall(b"POST /upload HTTP/1.1\r\nContent-Length: 60000000\r\n\r\n")
            self.assertIn(b"400", s.recv(100))

    def test_silent_connections_are_closed(self):
        with mock.patch.object(server, "HEADER_SECONDS", 0.3, create=True):
            with socket.create_connection(("127.0.0.1", self.port), timeout=8) as s:
                s.sendall(b"GET /health HTTP/1.1\r\nX: ")
                try:
                    self.assertEqual(s.recv(10), b"")
                except ConnectionResetError:
                    pass  # closed as well

    def test_dripping_body_is_closed(self):
        with mock.patch.object(server, "BODY_SECONDS", 0.5, create=True):
            with socket.create_connection(("127.0.0.1", self.port), timeout=8) as s:
                s.sendall(("POST /v1/chunk HTTP/1.1\r\nContent-Length: 1000\r\nAuthorization: Bearer %s\r\n\r\n"
                           % self.UP).encode())
                start = time.time()
                with self.assertRaises(OSError):
                    while time.time() - start < 6:
                        s.sendall(b" ")
                        time.sleep(0.1)

    def test_idle_connections_cannot_keep_the_watch_out(self):
        idle = [socket.create_connection(("127.0.0.1", self.port)) for _ in range(server.MAX_CONNECTIONS + 5)]
        try:
            time.sleep(0.3)
            self.assertEqual(self.call("GET", "/health")[0], 200)
            self.assertLessEqual(len(self.httpd._open), server.MAX_CONNECTIONS)
        finally:
            [s.close() for s in idle]

    def test_malformed_requests_get_an_answer(self):
        self.assertEqual(self.call("GET", "/v1/entries?since_ms=abc", token=self.READ)[0], 400)
        self.assertEqual(self.call("GET", "/v1/entries?since_ms=" + "9" * 40, token=self.READ)[0], 400)
        self.assertEqual(self.call("GET", "/v1/entries", headers={"Authorization": "Bearer \xe9"})[0], 401)
        self.assertEqual(self.call("GET", "/v1/entries", headers={"Authorization": "Basic !!!"})[0], 401)
        for body in (b"", b"{", b"[1]", b"\xff", b"[" * 5000):
            self.assertEqual(self.call("POST", "/v1/chunk", body, self.UP)[0], 400, body[:5])
        self.assertEqual(self.call("POST", "/upload", {"apiKey": "\ud800"})[0], 401)
        for bad in ({"rid": "a", "idx": "0", "total": 1}, {"rid": "a", "idx": 0, "total": 1, "data": "*"}, {}):
            self.assertEqual(self.call("POST", "/v1/chunk", bad, self.UP)[0], 400)
        self.assertEqual(self.call("POST", "/v1/commit", {"rid": "a"}, self.UP)[0], 400)

    def test_odd_metadata_does_not_block_the_recording(self):
        for i, source in enumerate((None, {"a": 1}, 5, "")):
            data = audio(seed=i)
            self.store.put_chunk("tb-%d" % i, 0, 1, data)
            code, r = self.call("POST", "/v1/commit", {"rid": "tb-%d" % i, "total": 1, "size": len(data),
                                                       "crc32": zlib.crc32(data), "meta": dict(META, source=source)}, self.UP)
            self.assertEqual((code, r["ok"]), (200, True), r)

    def test_disk_full_answer(self):
        with mock.patch.object(self.store, "put_chunk", side_effect=OSError(errno.ENOSPC, "C:\\secret\\path")):
            code, r = self.call("POST", "/v1/chunk", {"rid": "a", "idx": 0, "total": 1}, self.UP)
        self.assertEqual((code, r), (507, {"ok": False, "error": "DISK_FULL"}))

    def test_entries_can_all_be_read_and_late_syncs_are_seen(self):
        for i in range(12):
            self.upload("tb-%d" % i, audio(seed=i), dict(META, utcMs=META["utcMs"] + i))
        seen, after = [], 0
        while True:
            _, r = self.call("GET", "/v1/entries?changed_after=%d&limit=5" % after, token=self.READ)
            seen += [e["id"] for e in r["entries"]]
            after = r["next_change"]
            if not r["has_more"]:
                break
        self.assertEqual(seen, ["tb-%d" % i for i in range(12)])
        self.upload("tb-late", audio(seed=50), dict(META, utcMs=1))  # recorded long ago, synced now
        self.store.mark_transcribed("tb-3", "hi", {}, "m")
        _, r = self.call("GET", "/v1/entries?changed_after=%d" % after, token=self.READ)
        self.assertEqual([e["id"] for e in r["entries"]], ["tb-late", "tb-3"])
        _, r = self.call("GET", "/v1/entries", token=self.READ)  # unchanged default: newest recording first
        self.assertEqual((len(r["entries"]), r["entries"][0]["id"]), (13, "tb-11"))

    def test_timeline_escapes_everything(self):
        self.upload("tb-1", audio())
        self.store.mark_transcribed("tb-1", "<script>x</script> 100% & 'q'", {}, "m")
        self.upload("tb-2", audio(seed=2))
        self.store.mark_failed("tb-2", "<img src=x>")
        page = self.call("GET", "/", token=self.READ)[1].decode()
        self.assertNotIn("<script>", page)
        self.assertNotIn("<img", page)
        self.assertIn("100% &amp;", page)

    def test_second_server_on_the_same_port_is_refused(self):
        with self.assertRaises(OSError):
            server.serve(self.store, self.UP, self.READ, "127.0.0.1", self.port).server_close()


class PublicPortTest(HttpBase):
    upload_only = True

    def test_recording_can_be_uploaded(self):
        code, r = self.send_recording("tb-1", audio(300), self.UP)
        self.assertEqual((code, r.get("bytes")), (200, len(audio(300))), r)
        self.assertEqual(self.call("GET", "/health")[0], 200)

    def test_journal_cannot_be_read_even_with_the_read_token(self):
        self.httpd.app.allow_anonymous = lambda: True  # this test makes many such requests on purpose
        self.upload("tb-1", audio())
        self.store.mark_transcribed("tb-1", "private words", {}, "m")
        basic = {"Authorization": "Basic " + base64.b64encode(("me:" + self.READ).encode()).decode()}
        for path in ("/", "/v1/entries", "/v1/status", "/upload", "/v1/entries?changed_after=0", "//v1/entries",
                     "/health/../v1/entries", "/v1/chunk", "/v1/commit", "/%2e/", "/HEALTH", "/v1/entries#x"):
            for h in ({}, basic, {"Authorization": "Bearer " + self.READ}, {"Authorization": "Bearer " + self.UP}):
                code, body = self.call("GET", path, headers=h)
                self.assertEqual(code, 404, path)
                self.assertNotIn("private", str(body))
        for method in ("HEAD", "PUT", "DELETE", "PATCH", "OPTIONS"):
            self.assertEqual(self.call(method, "/", token=self.READ)[0], 404, method)
        for path in ("/upload", "/", "/v1/entries"):
            self.assertEqual(self.call("POST", path, {"apiKey": self.UP}, self.UP)[0], 404)

    def test_only_the_upload_token_counts(self):
        with mock.patch.object(server, "BAD_TOKEN_DELAY", 0):
            for t in (self.READ, "", "x", None):
                self.assertEqual(self.send_recording("tb-1", audio(), t)[0], 401)
            self.assertEqual(self.call("POST", "/v1/chunk", {"apiKey": self.UP})[0], 401)

    def test_body_and_staging_limits(self):
        big = {"rid": "a", "idx": 0, "total": 1, "data": "A" * 70000}
        self.assertEqual(self.call("POST", "/v1/chunk", big, self.UP)[1]["error"], "BAD_BODY_SIZE")
        self.assertEqual(self.call("POST", "/v1/commit", {"rid": "a", "total": 9, "size": 10 ** 9}, self.UP),
                         (413, {"ok": False, "error": "TOO_LARGE", "detail": "TOO_LARGE"}))

    def test_wrong_tokens_wait_and_the_watch_does_not(self):
        with mock.patch.object(server, "BAD_TOKEN_DELAY", 1.5):
            def guess(i):
                with contextlib.suppress(ConnectionError):  # those beyond the first few are dropped
                    self.call("POST", "/v1/chunk", {"a": 1}, "bad%d" % i)
            guesses = [threading.Thread(target=guess, args=(i,)) for i in range(20)]
            t = time.time()
            [g.start() for g in guesses]
            time.sleep(0.2)
            self.assertEqual(self.send_recording("tb-1", audio(), self.UP)[0], 200)
            self.assertLess(time.time() - t, 1.4)
            [g.join() for g in guesses]
            self.assertGreaterEqual(time.time() - t, 1.5)

    def test_refuses_weak_or_shared_tokens(self):
        for up, read in (("short", self.READ), (self.READ, self.READ)):
            with self.assertRaises(ValueError):
                server.serve(self.store, up, read, "127.0.0.1", 0, upload_only=True)


class CommandTest(Base):
    def tb(self, *args, **kw):
        return subprocess.run([sys.executable, os.path.join(ROOT, "server", "tb.py")] + list(args),
                              env=dict(os.environ, TB_DATA_DIR=self.dir), capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=60, **kw)

    def test_serve_stops_when_asked(self):
        self.assertEqual(self.tb("init").returncode, 0)
        p = os.path.join(self.dir, "config.json")
        with open(p, encoding="utf-8") as f:
            cfg = json.load(f)
        ports = []
        for _ in range(2):
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                ports.append(s.getsockname()[1])
        cfg.update(host="127.0.0.1", port=ports[0], upload_port=ports[1], prompt="caf\u00e9")
        with open(p, "w", encoding="utf-8-sig") as f:  # as Windows Notepad may save it
            json.dump(cfg, f, ensure_ascii=False)
        windows = sys.platform == "win32"
        proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "server", "tb.py"), "serve"],
                                env=dict(os.environ, TB_DATA_DIR=self.dir, GROQ_API_KEY="x"),
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if windows else 0)
        try:
            for port, code in ((ports[0], 401), (ports[1], 404)):
                for _ in range(100):
                    try:
                        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                        c.request("GET", "/")
                        self.assertEqual(c.getresponse().status, code)
                        break
                    except ConnectionError:
                        time.sleep(0.1)
                    finally:
                        c.close()
                else:
                    self.fail("server did not start")
            proc.send_signal(signal.CTRL_BREAK_EVENT if windows else signal.SIGTERM)
            self.assertEqual(proc.wait(10), 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    def test_status_prints_any_language(self):
        self.upload("tb-1", audio())
        self.store.mark_transcribed("tb-1", "\u65e5\u8a18 caf\u00e9", {}, "m")
        r = self.tb("status")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_retry_of_unknown_id_says_so(self):
        self.assertNotEqual(self.tb("retry", "nope").returncode, 0)

    @unittest.skipIf(os.name == "nt", "file modes")
    def test_only_the_owner_can_read(self):
        self.tb("init")
        for p in (self.dir, os.path.join(self.dir, "config.json"), os.path.join(self.dir, "thoughtband.sqlite3")):
            self.assertEqual(os.stat(p).st_mode & 0o077, 0, p)

    def test_configure_watch(self):
        import configure_watch
        self.tb("init")
        repo = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(repo, "watch-app"))

        def run(*args):
            with mock.patch.dict(os.environ, {"TB_DATA_DIR": self.dir}), mock.patch.object(configure_watch, "ROOT", repo), \
                    mock.patch.object(sys, "argv", ["x"] + list(args)), contextlib.redirect_stdout(io.StringIO()):
                configure_watch.main()
            with open(os.path.join(repo, "watch-app", "secrets.js"), encoding="utf-8") as f:
                return f.read()
        self.assertIn('["https://pc.example.ts.net"', run("--url", "https://pc.example.ts.net/"))
        with open(os.path.join(self.dir, "config.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        self.assertNotIn(cfg["read_token"], run("--url", "https://a.b"))
        with self.assertRaises(SystemExit):
            run("--no-lan")
        with self.assertRaises(SystemExit):
            run("--url", "pc.example.ts.net")
        with open(os.path.join(self.dir, "config.json"), "w", encoding="utf-8") as f:
            json.dump(dict(cfg, host="0.0.0.0"), f)
        self.assertIn(".local:8787", run())


if __name__ == "__main__":
    unittest.main()
