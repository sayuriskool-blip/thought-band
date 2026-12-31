"""Runs the watch app's real code (Node, Zepp APIs mocked), partly against this server.

With watch-app/node_modules installed (npm ci), the messages also go through the real @zeppos/zml
library on both ends; without it a small stand-in is used.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "server"))
sys.path.insert(0, os.path.join(ROOT, "tools"))

from thoughtband import zepp_opus  # noqa: E402
from thoughtband.server import serve  # noqa: E402
from thoughtband.store import Store  # noqa: E402


HARNESS = os.path.join(ROOT, "tools", "js-harness")


def run_node(script, **env):
    return subprocess.run(["node", "--import", "./register.mjs", script], cwd=HARNESS, env=dict(os.environ, **env),
                          capture_output=True, text=True, encoding="utf-8", timeout=120)


@unittest.skipUnless(shutil.which("node"), "needs node")
class WatchCodeAlone(unittest.TestCase):
    def check(self, script, **env):
        with tempfile.TemporaryDirectory() as tmp:
            r = run_node(script, HARNESS_DATA=tmp, HARNESS_URL="http://mac", HARNESS_TOKEN="up", **env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('"ok":true', r.stdout)

    def test_no_recording_lost_or_stuck(self):
        self.check("logic.mjs")

    def test_no_recording_lost_or_stuck_without_zml(self):
        self.check("logic.mjs", HARNESS_SIMPLE_ZML="1")

    def test_screen_and_recorder(self):
        self.check("page.mjs")


@unittest.skipUnless(shutil.which("node"), "needs node")
class WatchCodeAgainstServer(unittest.TestCase):
    def test_sync_protocol(self):
        tmp = tempfile.mkdtemp()
        try:
            store = Store(os.path.join(tmp, "mac"))
            httpd = serve(store, "up", "rd", "127.0.0.1", 0)
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            samples = os.path.join(tmp, "samples")
            os.makedirs(samples)
            texts = ["Woke up at seven and felt rested.", "Lunch was a turkey sandwich.",
                     "Took my medication at nine at night."]
            for i, t in enumerate(texts):
                out = os.path.join(samples, "%d.opus" % i)
                if shutil.which("say") and shutil.which("afconvert"):
                    import make_test_recording
                    make_test_recording.make(t, out)
                else:
                    pk = [bytes([0x48, i]) + bytes(40) for _ in range(100 + 50 * i)]
                    with open(out, "wb") as f:
                        f.write(zepp_opus.wrap_packets(pk))
            r = run_node("run.mjs", HARNESS_DATA=os.path.join(tmp, "watch"), HARNESS_SAMPLES=samples,
                         HARNESS_URL="http://127.0.0.1:%d" % httpd.server_address[1],
                         HARNESS_TOKEN="up", HARNESS_READ="rd")
            httpd.shutdown()
            httpd.server_close()
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn('"ok":true', r.stdout)
            rows = sorted((r for r in store.list() if r["rid"] != "tb-1790000000000"), key=lambda row: row["rid"])
            self.assertEqual(len(rows), 3)
            for i, row in enumerate(rows):  # bytes on the Mac are exactly the bytes from the watch
                with open(os.path.join(samples, "%d.opus" % i), "rb") as f:
                    self.assertEqual(store.raw_bytes(row), f.read())
        finally:
            shutil.rmtree(tmp, ignore_errors=True)  # Windows may still hold the database open


if __name__ == "__main__":
    unittest.main()
