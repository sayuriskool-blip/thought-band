"""What someone holding the upload token (it ships in the watch build) can and cannot do to this computer,
and the smaller findings of the second audit."""
import os
import socket
import subprocess
import sys
import threading
import time
import unittest
import zlib
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, "..")]

from test_reliability import Base, HttpBase, META, ROOT, audio  # noqa: E402
from thoughtband import groq, server, store as store_mod, zepp_opus  # noqa: E402
from thoughtband.store import Limits, Store, StoreError  # noqa: E402
from thoughtband.worker import Worker  # noqa: E402

MB = 2 ** 20
LIMITS = Limits(staged=40000, daily_bytes=100 * MB, daily_seconds=10 ** 6, total_bytes=1000 * MB)
LONG_PACKET = bytes([0x03 | (3 << 3), 2])  # two bytes that claim 2 x 60 ms


class StagingTest(Base):
    def junk(self, n, limits=LIMITS):
        for i in range(n):
            self.store.put_chunk("junk-%d" % i, 0, 2, b"x", limits=limits)

    def test_junk_cannot_lock_the_watch_out(self):
        self.junk(30)
        data = audio(400)
        half = len(data) // 2
        self.store.put_chunk("tb-1", 0, 2, data[:half], limits=LIMITS)
        for i in range(30, 33):
            self.store.put_chunk("junk-%d" % i, 0, 2, b"x", limits=LIMITS)
        self.store.put_chunk("tb-1", 1, 2, data[half:], limits=LIMITS)
        r = self.store.commit("tb-1", 2, len(data), zlib.crc32(data), META, limits=LIMITS)
        self.assertTrue(r["ok"])
        self.junk(40)
        self.assertEqual(self.store.raw_bytes(self.store.get("tb-1")), data)  # finished ones are never dropped

    def test_the_quietest_upload_goes_first_also_after_a_restart(self):
        for i, name in enumerate(("old", "older", "active")):
            self.store.put_chunk(name, 0, 2, b"x")
            t = time.time() - {"old": 100, "older": 200, "active": 1}[name]
            os.utime(os.path.join(self.dir, "incoming", name, "000000.part"), (t, t))
        s = Store(self.dir)
        s.put_chunk("new", 0, 2, b"x", limits=LIMITS._replace(staged=3 * 8192))
        self.assertEqual(sorted(os.listdir(s.incoming)), ["active", "new", "old"])

    def test_old_unfinished_uploads_expire(self):
        self.junk(2)
        t = time.time() - 8 * 86400
        os.utime(os.path.join(self.dir, "incoming", "junk-0", "000000.part"), (t, t))
        s = Store(self.dir)
        s.reconcile()
        self.assertEqual(os.listdir(s.incoming), ["junk-1"])

    def test_one_upload_cannot_use_all_the_room(self):
        with mock.patch.object(store_mod, "MAX_RECORDING_BYTES", 20000):
            with self.assertRaises(StoreError) as e:
                for i in range(100):
                    self.store.put_chunk("big", i, 100, b"x")
            self.assertEqual(e.exception.code, "TOO_LARGE")
            for _ in range(20):  # sending the same chunk again is not more data
                self.store.put_chunk("same", 0, 2, b"x" * 9000)


class LengthTest(Base):
    def test_small_file_claiming_hours_is_kept_but_never_decoded(self):
        data = zepp_opus.wrap_packets([LONG_PACKET] * 50000)  # 500 KB, 1.67 hours
        self.store.put_chunk("tb-1", 0, 1, data)
        self.assertTrue(self.store.commit("tb-1", 1, len(data), zlib.crc32(data), META)["ok"])
        row = self.store.get("tb-1")
        self.assertEqual((row["status"], self.store.raw_bytes(row)), ("too_long", data))
        self.assertIn("60 minutes", server.render_timeline(self.store))
        self.store.retry("tb-1")
        with mock.patch.object(groq, "api_key", lambda: "k"), \
                mock.patch.object(zepp_opus, "to_ogg", side_effect=AssertionError("decoded")):
            Worker(self.store, {}).run_once()
        self.assertEqual(self.store.get("tb-1")["status"], "too_long")
        self.assertEqual(self.store.due_for_transcription(), [])

    def test_half_an_hour_is_fine(self):
        self.upload("tb-1", audio(31 * 60 * 50), chunk=10 ** 7)
        self.assertEqual(self.store.get("tb-1")["status"], "received")

    def test_measure(self):
        for data in (audio(100), audio(5) + bytes(8) + audio(7), audio(100)[:-10], audio(3) + bytes(80)):
            packets, trailing = zepp_opus.parse_packets(data)
            self.assertEqual(zepp_opus.measure(data, 3600), (zepp_opus.duration_seconds(packets), trailing, False))
        zero = zepp_opus.wrap_packets([bytes([0x03, 0])] * 5000)  # frames that claim no time at all
        self.assertTrue(zepp_opus.measure(zero, 10)[2])


class QuotaTest(HttpBase):
    upload_only = True

    def limits(self, **kw):
        self.httpd.app.limits = LIMITS._replace(staged=10 ** 9, **kw)

    def test_daily_and_total_limits_refuse_with_507_and_keep_what_is_there(self):
        self.assertEqual(self.send_recording("tb-1", audio(seed=1), self.UP)[0], 200)
        for limit in ({"daily_bytes": MB}, {"daily_seconds": 3}, {"total_bytes": len(audio()) + 10}):
            self.limits(**limit)
            with self.assertLogs("thoughtband.server", "WARNING") as logs:
                code, r = self.send_recording("tb-2", audio(seed=2), self.UP)
            self.assertEqual((code, r["ok"]), (507, False), limit)
            self.assertIn("LIMIT", logs.output[-1])
            self.assertEqual(self.send_recording("tb-1", audio(seed=1), self.UP)[0], 200)  # lost ack still answered
        self.limits()
        self.assertEqual(self.send_recording("tb-2", audio(seed=2), self.UP)[0], 200)

    def test_yesterday_does_not_count(self):
        self.send_recording("tb-1", audio(seed=1), self.UP)
        self.db("UPDATE recordings SET received_at='2025-01-01T00:00:00+00:00'")
        self.limits(daily_bytes=MB)
        self.assertEqual(self.send_recording("tb-2", audio(seed=2), self.UP)[0], 200)

    def test_threads_are_limited_not_only_connections(self):
        before, peak = threading.active_count(), 0
        idle = []
        try:
            for i in range(400):
                idle.append(socket.create_connection(("127.0.0.1", self.port), timeout=20))
                peak = max(peak, threading.active_count() - before)
            t = time.time()
            self.assertEqual(self.send_recording("tb-1", audio(), self.UP)[0], 200)
            self.assertLess(time.time() - t, 5)
        finally:
            [s.close() for s in idle]
        self.assertLessEqual(peak, server.MAX_CONNECTIONS)

    def test_real_requests_survive_a_flood_of_wrong_tokens(self):
        # At most 1500 connections: more would use up this computer's own temporary ports.
        codes, answers = [], []

        def flood():
            for _ in range(10):
                try:
                    answers.append(self.call("POST", "/v1/chunk", {"a": 1}, "wrong")[0])
                except OSError:
                    answers.append("dropped")
        threads = [threading.Thread(target=flood, daemon=True) for _ in range(150)]
        [t.start() for t in threads]
        for i in range(20):
            codes.append(self.send_recording("tb-%d" % i, audio(seed=i), self.UP)[0])
        [t.join(60) for t in threads]
        self.assertEqual(codes, [200] * 20)
        self.assertLess(answers.count(401), 300)
        self.assertGreater(answers.count("dropped"), 1000)
        if os.name == "nt":  # dropped connections must not keep ports reserved
            out = subprocess.run(["netstat", "-n", "-p", "TCP"], capture_output=True, text=True).stdout
            waiting = [x for x in out.splitlines() if "TIME_WAIT" in x and ":%d " % self.port in x]
            self.assertLess(len(waiting), 700)

    def test_requests_without_the_token_have_a_budget_and_the_watch_does_not(self):
        def health(token):
            try:
                return self.call("GET", "/health", token=token)[0]
            except OSError:
                return "dropped"
        with mock.patch.object(server, "ANONYMOUS_PER_SECOND", 0):
            got = [health(None) for _ in range(60)]
            self.assertEqual((got[0], got[-1], got.count(200)), (200, "dropped", server.ANONYMOUS_BURST))
            self.assertEqual([health(self.UP) for _ in range(20)], [200] * 20)


class QueueTest(Base):
    def test_order_is_by_arrival_not_by_claimed_date(self):
        for i in range(3):
            self.upload("junk-%d" % i, audio(seed=i), {"utcMs": 1, "tzMin": 0})
        self.upload("tb-real", audio(seed=9))
        self.upload("junk-late", audio(seed=10), {"utcMs": 1, "tzMin": 0})
        self.assertEqual([r["rid"] for r in self.store.due_for_transcription()],
                         ["junk-0", "junk-1", "junk-2", "tb-real", "junk-late"])
        self.store.mark_failed("junk-0", "x", delay=-1)  # had its turn: new ones first
        self.assertEqual(self.store.due_for_transcription()[-1]["rid"], "junk-0")


class LeftoverTest(Base):
    def test_damaged_second_version_sent_with_another_date(self):
        a, b = audio(100), audio(150)
        self.upload("tb-1", a)
        with self.assertRaises(StoreError):
            self.upload("tb-1", b)
        self.upload("tb-1", b)
        second = [r for r in self.store.list() if r["rid"] != "tb-1"][0]
        os.remove(os.path.join(self.store.audio, second["raw_path"]))
        with self.assertRaises(StoreError):
            self.upload("tb-1", b)
        self.upload("tb-1", b, {"utcMs": 1600000000000, "tzMin": 0})
        self.assertEqual(self.store.raw_bytes(self.store.get(second["rid"])), b)

    def test_second_version_of_a_longest_id_is_indexed_again(self):
        rid = "a" * 80
        self.upload(rid, audio(100))
        with self.assertRaises(StoreError):
            self.upload(rid, audio(150))
        self.upload(rid, audio(150))
        self.db("DELETE FROM recordings")
        self.assertEqual(Store(self.dir).reconcile()["adopted"], 2)

    def test_cut_off_writes_are_cleaned_up(self):
        self.upload("tb-1", audio())
        p = os.path.join(self.dir, "audio", "2025", "12", "tb-2.zopus.0a1b2c3d.tmp")
        open(p, "wb").close()
        self.store.reconcile()
        self.assertFalse(os.path.exists(p))


class TokenTest(Base):
    def test_replaced_token_works_without_a_restart(self):
        import tb
        with mock.patch.dict(os.environ, {"TB_DATA_DIR": self.dir}):
            def run(cmd):
                return subprocess.run([sys.executable, os.path.join(ROOT, "server", "tb.py"), cmd],
                                      capture_output=True, text=True)
            run("init")
            old = tb.load_config()
            app = mock.Mock(upload_token=old["token"])
            with mock.patch.object(tb.time, "sleep", lambda s, real=time.sleep: real(0.05)):
                threading.Thread(target=tb._follow_token, args=(old["token"], old["read_token"], [app]),
                                 daemon=True).start()
                r = run("new-upload-token")
                new = tb.load_config()
                self.assertNotIn(new["token"], r.stdout + r.stderr)
                self.assertNotEqual(new["token"], old["token"])
                self.assertEqual(new["read_token"], old["read_token"])
                for _ in range(100):
                    if app.upload_token == new["token"]:
                        break
                    time.sleep(0.05)
            self.assertEqual(app.upload_token, new["token"])


class ChildTest(Base):
    def test_speech_without_words_is_found(self):
        from thoughtband.whisper_child import RATE, without_text
        speech = [{"start": 0, "end": 10 * RATE}, {"start": 20 * RATE, "end": 24 * RATE}]
        self.assertEqual(without_text(speech, [(i / 2, i / 2 + 0.5) for i in range(12)]),
                         [{"start": 6, "end": 9.6}, {"start": 20.4, "end": 23.6}])
        spoken = [(i / 2, i / 2 + 0.5) for i in range(48)]
        self.assertEqual(without_text(speech, spoken), [])
        # one word stretched over a sentence that is missing
        self.assertEqual(without_text(speech[:1], [(0.4, 1), (1, 9), (9, 9.6)]), [{"start": 1.7, "end": 8.3}])

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_memory_limit_is_hard(self):
        code = ("import sys; sys.path.insert(0, %r)\nfrom thoughtband.whisper_child import limit_memory\n"
                "limit_memory(300)\nbytearray(100 * 2**20)\nprint('small ok', flush=True)\n"
                "try: bytearray(500 * 2**20)\nexcept MemoryError: print('refused')\n" % os.path.join(ROOT, "server"))
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True).stdout
        self.assertEqual(out.split("\n")[:2], ["small ok", "refused"])


if __name__ == "__main__":
    unittest.main()
