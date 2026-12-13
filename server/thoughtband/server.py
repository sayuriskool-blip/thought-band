"""HTTP API on the Mac. Python standard library only.

Watch protocol (sent by the watch app, relayed unchanged by the phone Side Service):
  POST /v1/chunk   {rid, idx, total, data: base64}             -> {ok, rid, idx}
  POST /v1/commit  {rid, total, size, crc32, meta}              -> {ok, rid, bytes, status}
The watch deletes its copy only after /v1/commit returns ok with the same rid and byte count.

Also:
  GET  /health                       no auth
  GET  /v1/status, /v1/entries       Bearer read token
  POST /upload                       DuDu-compatible single-request upload (fallback path)
  GET  /                             timeline viewer (HTTP Basic auth, password = read token)
"""

import base64
import binascii
import datetime as _dt
import hmac
import html
import json
import logging
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlparse

from .store import Store, StoreError

log = logging.getLogger("thoughtband.server")
MAX_BODY = 64 * 1024 * 1024
VERSION = "0.1.0"
DUDU_NAME = re.compile(r"record_(\d{8})_(\d{6})")


class App:
    """Two secrets: the upload token is built into the watch app (and therefore also
    uploaded to Zepp by `zeus preview`), so it can only add recordings. Reading the
    journal needs the read token, which stays on the Mac and the iPhone."""

    def __init__(self, store: Store, upload_token: str, read_token: str, worker=None):
        self.store = store
        self.upload_token = upload_token
        self.read_token = read_token
        self.worker = worker

    def _valid(self, presented: str, scope: str) -> bool:
        ok = [self.read_token] if scope == "read" else [self.upload_token, self.read_token]
        return any(t and hmac.compare_digest(presented, t) for t in ok)

    def authorized(self, handler: "Handler", scope: str, body: Optional[Dict[str, Any]] = None) -> bool:
        auth = handler.headers.get("Authorization", "")
        if auth.startswith("Bearer ") and self._valid(auth[7:].strip(), scope):
            return True
        if auth.startswith("Basic "):
            try:
                _, _, pw = base64.b64decode(auth[6:]).decode("utf-8").partition(":")
                if self._valid(pw, scope):
                    return True
            except (ValueError, binascii.Error, UnicodeDecodeError):
                pass
        if body and isinstance(body.get("apiKey"), str) and self._valid(body["apiKey"], scope):
            return True
        return False

    def kick(self) -> None:
        if self.worker:
            self.worker.wake.set()


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = "ThoughtBand/" + VERSION

        def log_message(self, fmt, *args):
            log.info("%s %s", self.address_string(), fmt % args)

        def _send(self, code: int, obj: Any, ctype: str = "application/json") -> None:
            data = obj if isinstance(obj, bytes) else json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _body(self) -> Dict[str, Any]:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > MAX_BODY:
                raise StoreError("BAD_BODY_SIZE")
            raw = self.rfile.read(n)
            try:
                obj = json.loads(raw.decode("utf-8"))
            except ValueError:
                raise StoreError("BAD_JSON")
            if not isinstance(obj, dict):
                raise StoreError("BAD_JSON")
            return obj

        def do_GET(self):
            u = urlparse(self.path)
            if u.path == "/health":
                return self._send(200, {"ok": True, "service": "thought-band", "version": VERSION})
            if not app.authorized(self, "read"):
                if u.path == "/":
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", 'Basic realm="Thought Band"')
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                return self._send(401, {"ok": False, "error": "UNAUTHORIZED"})
            if u.path == "/v1/status":
                return self._send(200, {"ok": True, "counts": app.store.counts()})
            if u.path == "/v1/entries":
                q = parse_qs(u.query)
                since = int(q["since_ms"][0]) if "since_ms" in q else None
                rows = app.store.list(since_ms=since)
                return self._send(200, {"ok": True, "entries": [
                    dict(app.store.entry_json(r), status=r["status"]) for r in rows]})
            if u.path == "/":
                return self._send(200, render_timeline(app.store).encode("utf-8"),
                                  "text/html; charset=utf-8")
            return self._send(404, {"ok": False, "error": "NOT_FOUND"})

        def do_POST(self):
            path = urlparse(self.path).path
            try:
                body = self._body()
                if not app.authorized(self, "upload", body):
                    return self._send(401, {"ok": False, "error": "UNAUTHORIZED"})
                if path == "/v1/chunk":
                    data = base64.b64decode(body.get("data") or "", validate=True)
                    res = app.store.put_chunk(body.get("rid"), body.get("idx"), body.get("total"), data)
                    return self._send(200, res)
                if path == "/v1/commit":
                    meta = body.get("meta") if isinstance(body.get("meta"), dict) else {}
                    res = app.store.commit(body.get("rid"), int(body.get("total")), int(body.get("size")),
                                           body.get("crc32"), meta, source=meta.get("source", "bip6"))
                    log.info("committed %s (%d bytes, already=%s)", res["rid"], res["bytes"],
                             res["already_committed"])
                    app.kick()
                    return self._send(200, res)
                if path == "/upload":
                    return self._send(200, dudu_upload(app, body))
                return self._send(404, {"ok": False, "error": "NOT_FOUND"})
            except StoreError as e:
                log.warning("%s rejected: %s %s", path, e.code, e)
                return self._send(400 if e.code != "RID_CONFLICT" else 409,
                                  {"ok": False, "error": e.code, "detail": str(e)})
            except (binascii.Error, ValueError, TypeError) as e:
                return self._send(400, {"ok": False, "error": "BAD_REQUEST", "detail": str(e)})
            except Exception as e:  # never leave the watch hanging without an answer
                log.exception("unhandled error on %s", path)
                return self._send(500, {"ok": False, "error": "SERVER_ERROR", "detail": str(e)[:200]})

    return Handler


def dudu_upload(app: App, body: Dict[str, Any]) -> Dict[str, Any]:
    """Accept uploads from the unmodified DuDu watch app (fileName = local wall-clock time)."""
    name = str(body.get("fileName") or "")
    data = base64.b64decode(body.get("data") or "", validate=True)
    if not data:
        raise StoreError("EMPTY_AUDIO")
    m = DUDU_NAME.search(name)
    meta: Dict[str, Any] = {"source": "dudu", "fileName": name}
    if m:
        local = _dt.datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S")
        aware = local.astimezone()  # DuDu sends no zone: assume the Mac's zone at that date
        meta.update(local=local.isoformat(), utcMs=int(aware.timestamp() * 1000),
                    tzMin=int(aware.utcoffset().total_seconds() // 60), tzAssumed=True)
        rid = "dudu-%s_%s" % (m.group(1), m.group(2))
    else:
        rid = "dudu-" + re.sub(r"[^A-Za-z0-9_.-]", "_", name)[:60]
    res = app.store.store_whole(rid, data, meta, source="dudu")
    app.kick()
    return dict(res, text="Received")


def render_timeline(store: Store) -> str:
    rows = sorted(store.list(limit=1000), key=lambda r: r["started_utc_ms"] or 0)
    days: Dict[str, list] = {}
    for r in rows:
        day = (r["local_start"] or r["received_at"])[:10]
        days.setdefault(day, []).append(r)
    out = []
    for day in sorted(days, reverse=True):
        items = []
        for r in days[day]:
            t = (r["local_start"] or "")[11:16]
            dur = "%d:%02d" % divmod(int(r["duration_s"] or 0), 60)
            text = r["transcript"] if r["status"] == "transcribed" else "(%s%s)" % (
                r["status"], ": " + r["last_error"] if r["last_error"] else "")
            items.append('<li><time>%s</time><span class="d">%s</span><p>%s</p></li>'
                         % (html.escape(t), dur, html.escape(text or "")))
        out.append("<section><h2>%s</h2><ol>%s</ol></section>" % (html.escape(day), "".join(items)))
    counts = store.counts()
    return TEMPLATE % {"body": "".join(out) or "<p>No recordings yet.</p>",
                       "counts": html.escape(", ".join("%s %d" % kv for kv in sorted(counts.items())))}


TEMPLATE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Thought Band</title><style>
body{font:16px/1.45 -apple-system,system-ui,sans-serif;margin:0 auto;max-width:42rem;padding:1rem;color:#1d1d1f;background:#fbfbfd}
h1{font-size:1.2rem;margin:.5rem 0}small{color:#86868b}
h2{font-size:.95rem;color:#6e6e73;margin:1.6rem 0 .4rem}
ol{list-style:none;margin:0;padding:0 0 0 1rem;border-left:2px solid #d2d2d7}
li{position:relative;margin:0 0 1rem}
li:before{content:"";position:absolute;left:-1.42rem;top:.45rem;width:.6rem;height:.6rem;border-radius:50%%;background:#0071e3}
time{font-weight:600;margin-right:.5rem}.d{color:#86868b;font-size:.85rem}
p{margin:.2rem 0 0;white-space:pre-wrap}
@media (prefers-color-scheme:dark){body{background:#000;color:#f5f5f7}ol{border-color:#424245}}
</style></head><body><h1>Thought Band</h1><small>%(counts)s</small>%(body)s</body></html>"""


def serve(store: Store, upload_token: str, read_token: str, host: str, port: int,
          worker=None) -> ThreadingHTTPServer:
    app = App(store, upload_token, read_token, worker)
    httpd = ThreadingHTTPServer((host, port), make_handler(app))
    httpd.daemon_threads = True
    return httpd
