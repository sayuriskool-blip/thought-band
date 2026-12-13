"""Runs the watch app's real sync code and phone relay (Node, Zepp APIs mocked) against this server."""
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
            env = dict(os.environ, HARNESS_DATA=os.path.join(tmp, "watch"), HARNESS_SAMPLES=samples,
                       HARNESS_URL="http://127.0.0.1:%d" % httpd.server_address[1],
                       HARNESS_TOKEN="up", HARNESS_READ="rd")
            h = os.path.join(ROOT, "tools", "js-harness")
            r = subprocess.run(["node", "--import", "./register.mjs", "run.mjs"], cwd=h, env=env,
                               capture_output=True, text=True, timeout=120)
            httpd.shutdown()
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn('"ok":true', r.stdout)
            rows = sorted(store.list(), key=lambda row: row["rid"])
            self.assertEqual(len(rows), 3)
            for i, row in enumerate(rows):  # bytes on the Mac are exactly the bytes from the watch
                with open(os.path.join(samples, "%d.opus" % i), "rb") as f:
                    self.assertEqual(store.raw_bytes(row), f.read())
        finally:
            shutil.rmtree(tmp)


if __name__ == "__main__":
    unittest.main()
