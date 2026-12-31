"""The local transcriber's process handling, with a stand-in for the model. No GPU or extra package needed."""
import os
import sys
import textwrap
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, "..")]

from test_reliability import Base, META, audio  # noqa: E402
from thoughtband import groq, local_whisper, server  # noqa: E402
from thoughtband.worker import Worker  # noqa: E402

FAKE = """
import json, os, sys
mode = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "mode")).read()
if mode == "oom at start":
    print(json.dumps({"error": "RuntimeError: CUDA failed with error out of memory", "oom": True})); sys.exit(1)
print(json.dumps({"ready": True}), flush=True)
for line in sys.stdin:
    req = json.loads(line)
    assert open(req["audio"], "rb").read(4) == b"OggS"
    if mode == "crash":
        os._exit(3)
    if mode == "hang":
        import time; time.sleep(60)
    if mode == "oom":
        out = {"error": "CUDA out of memory", "oom": True}
    elif mode == "silence":
        out = {"result": {"text": "", "segments": [], "skipped": [{"start": 0.0, "end": 2.0}]}}
    else:
        out = {"result": {"text": "caf\\u00e9", "segments": [{"start": 0.5, "end": 1, "text": " caf\\u00e9"}]}}
    print(json.dumps(out), flush=True)
"""


class LocalTest(Base):
    def setUp(self):
        super().setUp()
        self.child = os.path.join(self.tmp, "child.py")
        with open(self.child, "w") as f:
            f.write(textwrap.dedent(FAKE))
        self.mode("ok")
        self.free = 20000
        for p in (mock.patch.object(local_whisper, "CHILD", self.child),
                  mock.patch.object(local_whisper, "free_gpu_mb", lambda: self.free),
                  mock.patch.object(groq, "transcribe", side_effect=AssertionError("audio sent to Groq")),
                  mock.patch.object(groq, "api_key", side_effect=AssertionError("key not needed"))):
            p.start()
            self.addCleanup(p.stop)
        self.worker = Worker(self.store, {"transcriber": "local", "local_python": sys.executable,
                                          "local_model": self.tmp, "local_idle_s": 1000})
        self.addCleanup(self.worker.stop)
        self.upload("tb-1", audio(), META)

    def mode(self, name):
        with open(os.path.join(self.tmp, "mode"), "w") as f:
            f.write(name)

    def run_again(self):
        self.db("UPDATE recordings SET next_attempt_at=0")
        self.worker._paused_until = 0
        self.worker.run_once()
        return self.store.get("tb-1")

    def test_same_result_as_groq(self):
        row = self.run_again()
        self.assertEqual((row["status"], row["transcript"]), ("transcribed", "caf\u00e9"))
        self.assertTrue(row["model"].startswith("faster-whisper/"))
        self.assertEqual(self.store.entry_json(row)["segments"], [{"start": 0.5, "end": 1, "text": " caf\u00e9"}])

    def test_silence_is_marked_and_the_audio_kept(self):
        self.mode("silence")
        row = self.run_again()
        entry = self.store.entry_json(row)
        self.assertEqual((entry["text"], entry["no_speech_detected"]), ("", True))
        self.assertEqual(entry["skipped_spans"], [{"start": 0.0, "end": 2.0}])
        self.assertEqual(self.store.raw_bytes(row), audio())
        self.assertIn("(no speech detected)", server.render_timeline(self.store))

    def test_full_gpu_means_wait_not_failure(self):
        for mode in ("oom", "oom at start"):
            self.mode(mode)
            row = self.run_again()
            self.assertEqual((row["status"], row["attempts"]), ("failed", 0), mode)
            self.assertGreater(self.worker._paused_until, time.time() + 60)
            self.assertIsNone(self.worker._local._child)  # its memory was given back
        self.mode("ok")
        self.free = 100
        self.assertIn("GPU busy", self.run_again()["last_error"])
        self.assertIsNone(self.worker._local._child)
        self.free = 20000
        self.assertEqual(self.run_again()["status"], "transcribed")

    def test_crash_of_the_model_process_is_survived(self):
        self.mode("crash")
        self.assertEqual(self.run_again()["status"], "failed")
        self.mode("ok")
        self.assertEqual(self.run_again()["status"], "transcribed")

    def test_gpu_is_freed_when_idle(self):
        self.run_again()
        child = self.worker._local._child
        self.worker.run_once()
        self.assertIsNone(child.poll())
        self.worker._local.idle_s = 0
        self.worker.run_once()
        self.assertIsNotNone(child.poll())

    def test_audio_copies_stay_in_the_data_folder_and_are_cleaned_up(self):
        tmp = os.path.join(self.dir, "tmp")
        with mock.patch.object(local_whisper.os, "remove", side_effect=OSError("killed here")):
            self.run_again()
        self.assertEqual(len(os.listdir(tmp)), 1)
        w = Worker(self.store, {"transcriber": "local", "local_model": self.tmp})
        w.start()
        w.stop()
        w.join(10)
        self.assertEqual(os.listdir(tmp), [])

    def test_recording_that_takes_too_long_is_stopped(self):
        with mock.patch.object(local_whisper, "TIME_LIMIT_S", 0.5):
            self.mode("hang")
            start = time.time()
            row = self.run_again()
        self.assertLess(time.time() - start, 15)
        self.assertEqual(row["status"], "failed")
        self.assertIsNone(self.worker._local._child)

    def test_choice_of_transcriber(self):
        self.assertIsNone(Worker(self.store, {})._local)  # configs from before the setting existed
        with self.assertRaises(ValueError):
            Worker(self.store, {"transcriber": "other"})


if __name__ == "__main__":
    unittest.main()
