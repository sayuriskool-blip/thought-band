#!/usr/bin/env python3
"""Thought Band server CLI.

  tb.py init               create ~/ThoughtBand/config.json with a random token
  tb.py serve              run the HTTP API and the transcription worker
  tb.py status             counts and the last recordings
  tb.py import FILE [--start ISO8601]   add a Zepp .opus file by hand
  tb.py retry RID          re-queue a failed transcription
  tb.py token              print the upload-only token (built into the watch app)
  tb.py read-token         print the read token (timeline viewer / iPhone app)
  tb.py new-upload-token   replace the upload token, e.g. if someone else may have it. The old one stops
                           working within seconds; then run tools/configure_watch.py and rebuild the watch app
  tb.py set-key            Windows: store the Groq key, encrypted (on a Mac use the Keychain, see README)

--data-dir DIR before the command replaces the TB_DATA_DIR environment variable.

config.json settings beyond the obvious:
  upload_port   second port for the internet (e.g. through a tunnel): upload only, the journal is not
                reachable there. 0 = off. upload_host defaults to 127.0.0.1.
  upload_daily_mb, upload_daily_hours, upload_total_mb
                limits of that port (1024, 12, 51200). Beyond them it refuses, and the watch keeps its files.
  transcriber   "groq" (default) or "local" (faster-whisper on this computer's GPU,
                see tools/setup_local_transcriber.ps1)
"""

import argparse
import datetime as dt
import getpass
import json
import logging
import logging.handlers
import os
import secrets
import signal
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from thoughtband.store import Store, _fsync_write  # noqa: E402
from thoughtband.server import PUBLIC_LIMITS, serve  # noqa: E402
from thoughtband.worker import Worker  # noqa: E402
from thoughtband import groq  # noqa: E402

DEFAULTS = {
    "port": 8787,
    "host": "0.0.0.0",
    "groq_model": "whisper-large-v3",
    "language": "en",
    "prompt": "",
    "publish_delay_s": 20,
    "upload_port": 0,
    "upload_host": "127.0.0.1",
    "upload_daily_mb": 1024,
    "upload_daily_hours": 12,
    "upload_total_mb": 51200,
    "transcriber": "groq",
}


def data_dir() -> str:
    return os.path.expanduser(os.environ.get("TB_DATA_DIR", "~/ThoughtBand"))


def load_config(create: bool = False) -> dict:
    path = os.path.join(data_dir(), "config.json")
    if not os.path.exists(path):
        if not create:
            sys.exit("No config at %s; run: tb.py init" % path)
        os.makedirs(data_dir(), exist_ok=True)
        if sys.platform == "win32":
            from thoughtband import winkey
            winkey.make_private(data_dir())
        cfg = dict(DEFAULTS, token=secrets.token_urlsafe(24), read_token=secrets.token_urlsafe(32))
        if sys.platform == "win32":
            cfg["host"] = "127.0.0.1"  # listening on the network would need a firewall change
        _fsync_write(path, json.dumps(cfg, indent=2).encode("utf-8"))  # 0600 through the umask in main()
        print("Created", path)
    with open(path, encoding="utf-8-sig") as f:  # Windows editors may add a byte order mark
        return dict(DEFAULTS, **json.load(f))


def setup_logging() -> None:
    os.makedirs(os.path.join(data_dir(), "logs"), exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    fh = logging.handlers.RotatingFileHandler(os.path.join(data_dir(), "logs", "server.log"),
                                              maxBytes=2_000_000, backupCount=5, encoding="utf-8")
    fh.setFormatter(fmt)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(fh)
    if sys.stderr is not None and sys.stderr.isatty():
        # Only for a person watching. As a service, stderr goes to a file that nothing ever trims.
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        root.addHandler(sh)


def cmd_serve(cfg: dict) -> None:
    setup_logging()
    try:
        _serve(cfg)
    except Exception:
        logging.exception("the server stopped because of an error")
        raise


def _serve(cfg: dict) -> None:
    for name in ("token", "read_token"):
        if len(cfg.get(name) or "") < 20:
            logging.warning("%s in config.json is short enough to guess; use a long random one", name)
    store = Store(data_dir())
    worker = Worker(store, cfg)
    # Take the ports first: if another copy is running, this one must stop before touching anything.
    servers = [serve(store, cfg["token"], cfg["read_token"], cfg["host"], int(cfg["port"]), worker)]
    if int(cfg.get("upload_port") or 0):
        limits = PUBLIC_LIMITS._replace(daily_bytes=int(cfg["upload_daily_mb"] * 2 ** 20),
                                        daily_seconds=cfg["upload_daily_hours"] * 3600,
                                        total_bytes=int(cfg["upload_total_mb"] * 2 ** 20))
        servers.append(serve(store, cfg["token"], cfg["read_token"], cfg["upload_host"], int(cfg["upload_port"]),
                             worker, upload_only=True, limits=limits))
    found = store.reconcile()
    if any(found.values()):
        logging.warning("startup check: %(adopted)d recordings re-indexed, %(missing)d with missing audio", found)
    worker.start()
    how = "local Whisper" if cfg["transcriber"] == "local" else \
        "Groq, key %s" % ("found" if groq.api_key() else "MISSING")
    logging.info("Thought Band listening on %s, data in %s (%s)",
                 " and ".join("%s:%s" % h.server_address[:2] for h in servers), data_dir(), how)

    def stop(*_):
        # From another thread: shutdown() waits for serve_forever(), which this one may be running.
        for h in servers:
            threading.Thread(target=h.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, stop)
    if hasattr(signal, "SIGBREAK"):  # Windows
        signal.signal(signal.SIGBREAK, stop)
    threading.Thread(target=_follow_token, args=(cfg["token"], cfg["read_token"], [h.app for h in servers]),
                     daemon=True).start()
    for h in servers[1:]:
        threading.Thread(target=h.serve_forever, daemon=True).start()
    try:
        servers[0].serve_forever()
    except KeyboardInterrupt:
        pass
    worker.stop()
    for h in servers:
        h.server_close()
    worker.join(5)
    logging.info("stopped")


def _follow_token(token: str, read_token: str, apps: list) -> None:
    """Use a replaced upload token without a restart, so a leaked one stops working at once."""
    while True:
        time.sleep(3)
        try:
            new = load_config().get("token")
        except (OSError, ValueError, SystemExit):
            continue
        if isinstance(new, str) and new != token and len(new) >= 20 and new != read_token:
            token = new
            for app in apps:
                app.upload_token = new
            logging.warning("the upload token was replaced; the old one no longer works")


def cmd_new_upload_token() -> None:
    load_config()
    path = os.path.join(data_dir(), "config.json")
    with open(path, encoding="utf-8-sig") as f:
        cfg = json.load(f)
    cfg["token"] = secrets.token_urlsafe(24)
    _fsync_write(path, json.dumps(cfg, indent=2, ensure_ascii=False).encode("utf-8"))
    print("Done. A running server switches within seconds. The watch cannot sync until you run "
          "tools/configure_watch.py and install the rebuilt app; its recordings are kept.")


def cmd_set_key() -> None:
    if sys.platform != "win32":
        sys.exit("On a Mac the key goes in the Keychain:\n"
                 "  security add-generic-password -s %s -a groq -w" % groq.KEYCHAIN_SERVICE)
    from thoughtband import winkey
    load_config()  # the data folder must exist and be set up
    key = (getpass.getpass("Groq API key (not shown): ") if sys.stdin.isatty() else sys.stdin.readline()).strip()
    if not key or not key.isascii() or not key.isprintable() or " " in key:
        sys.exit("That does not look like a key; nothing was saved.")
    print("Saved, encrypted, in", winkey.save(key))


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
    os.umask(0o077)  # health data: new files are for this user only
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")  # a Windows console may not have every character
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--data-dir")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init")
    sub.add_parser("serve")
    sub.add_parser("status")
    sub.add_parser("token")
    sub.add_parser("read-token")
    sub.add_parser("set-key")
    sub.add_parser("new-upload-token")
    pi = sub.add_parser("import")
    pi.add_argument("file")
    pi.add_argument("--start", default="")
    pr = sub.add_parser("retry")
    pr.add_argument("rid")
    a = p.parse_args()
    if a.data_dir:
        os.environ["TB_DATA_DIR"] = os.path.abspath(a.data_dir)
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
        if not Store(data_dir()).retry(a.rid):
            sys.exit("No recording with id " + a.rid)
    elif a.cmd == "new-upload-token":
        cmd_new_upload_token()
    elif a.cmd == "set-key":
        cmd_set_key()


if __name__ == "__main__":
    main()
