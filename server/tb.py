#!/usr/bin/env python3
"""Thought Band server CLI.

  tb.py init               create ~/ThoughtBand/config.json with a random token
  tb.py serve              run the HTTP API and the transcription worker
  tb.py status             counts and the last recordings
  tb.py import FILE [--start ISO8601]   add a Zepp .opus file by hand
  tb.py retry RID          re-queue a failed transcription
  tb.py token              print the upload-only token (built into the watch app)
  tb.py read-token         print the read token (timeline viewer / iPhone app)
"""

import argparse
import datetime as dt
import json
import logging
import logging.handlers
import os
import secrets
import signal
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from thoughtband.store import Store  # noqa: E402
from thoughtband.server import serve  # noqa: E402
from thoughtband.worker import Worker  # noqa: E402
from thoughtband import groq  # noqa: E402

DEFAULTS = {
    "port": 8787,
    "host": "0.0.0.0",
    "groq_model": "whisper-large-v3",
    "language": "en",
    "prompt": "",
    "publish_delay_s": 20,
}


def data_dir() -> str:
    return os.path.expanduser(os.environ.get("TB_DATA_DIR", "~/ThoughtBand"))


def load_config(create: bool = False) -> dict:
    path = os.path.join(data_dir(), "config.json")
    if not os.path.exists(path):
        if not create:
            sys.exit("No config at %s; run: tb.py init" % path)
        os.makedirs(data_dir(), exist_ok=True)
        cfg = dict(DEFAULTS, token=secrets.token_urlsafe(24), read_token=secrets.token_urlsafe(32))
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(cfg, f, indent=2)
        print("Created", path)
    with open(path) as f:
        return dict(DEFAULTS, **json.load(f))


def setup_logging() -> None:
    os.makedirs(os.path.join(data_dir(), "logs"), exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    fh = logging.handlers.RotatingFileHandler(os.path.join(data_dir(), "logs", "server.log"),
                                              maxBytes=2_000_000, backupCount=5)
    fh.setFormatter(fmt)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(fh)
    root.addHandler(sh)


def cmd_serve(cfg: dict) -> None:
    setup_logging()
    store = Store(data_dir())
    worker = Worker(store, cfg)
    worker.start()
    httpd = serve(store, cfg["token"], cfg["read_token"], cfg["host"], int(cfg["port"]), worker)
    logging.info("Thought Band listening on %s:%s, data in %s (Groq key %s)", cfg["host"], cfg["port"],
                 data_dir(), "found" if groq.api_key() else "MISSING")
    signal.signal(signal.SIGTERM, lambda *_: (worker.stop(), httpd.shutdown()))
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    worker.stop()


def cmd_status() -> None:
    store = Store(data_dir())
    print("counts:", store.counts())
    for r in store.list(limit=10):
        print("%-28s %-12s %-25s %6.1fs  %s" % (
            r["rid"], r["status"], r["local_start"], r["duration_s"] or 0,
            (r["transcript"] or r["last_error"] or "")[:60]))


def cmd_import(path: str, start: str) -> None:
    store = Store(data_dir())
    with open(path, "rb") as f:
        data = f.read()
    when = dt.datetime.fromisoformat(start) if start else dt.datetime.now().astimezone()
    if when.tzinfo is None:
        when = when.astimezone()
    utc_ms = int(when.timestamp() * 1000)
    meta = {"utcMs": utc_ms, "tzMin": int(when.utcoffset().total_seconds() // 60),
            "source": "import", "fileName": os.path.basename(path)}
    print(store.store_whole("import-%d" % utc_ms, data, meta, source="import"))


def main() -> None:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init")
    sub.add_parser("serve")
    sub.add_parser("status")
    sub.add_parser("token")
    sub.add_parser("read-token")
    pi = sub.add_parser("import")
    pi.add_argument("file")
    pi.add_argument("--start", default="")
    pr = sub.add_parser("retry")
    pr.add_argument("rid")
    a = p.parse_args()
    if a.cmd == "init":
        load_config(create=True)
        Store(data_dir())
    elif a.cmd == "serve":
        cmd_serve(load_config())
    elif a.cmd == "status":
        cmd_status()
    elif a.cmd == "token":
        print(load_config()["token"])
    elif a.cmd == "read-token":
        print(load_config()["read_token"])
    elif a.cmd == "import":
        cmd_import(a.file, a.start)
    elif a.cmd == "retry":
        Store(data_dir()).retry(a.rid)


if __name__ == "__main__":
    main()
