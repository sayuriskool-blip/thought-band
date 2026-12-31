"""HTTP API. Python standard library only.

Watch protocol (sent by the watch app, relayed unchanged by the phone Side Service):
  POST /v1/chunk   {rid, idx, total, data: base64}             -> {ok, rid, idx}
  POST /v1/commit  {rid, total, size, crc32, meta}              -> {ok, rid, bytes, status}
The watch deletes its copy only after /v1/commit returns ok with the same rid and byte count.

Also:
  GET  /health                       no auth
  GET  /v1/status, /v1/entries       Bearer read token
         /v1/entries                   newest first by recording time: since_ms=, limit=
         /v1/entries?changed_after=N   everything added or updated after change N, oldest change first.
                                       Start at 0, then pass the returned next_change while has_more.
  POST /upload                       DuDu-compatible single-request upload (fallback path)
  GET  /                             timeline viewer (HTTP Basic auth, password = read token)

An optional second port ("upload_port") is meant to be the only one reachable from the internet.
It serves /health, /v1/chunk and /v1/commit with the upload token, and 404 for everything else.
"""

import base64
import binascii
import datetime as _dt
import hmac
import html
import json
import logging
import os
import re
import socket
import struct
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from .store import Limits, Store, StoreError, clean_local, day_of, is_disk_full

log = logging.getLogger("thoughtband.server")
MAX_BODY = 64 * 1024 * 1024
UNAUTH_UPLOAD_BODY = 4 * 1024 * 1024  # DuDu sends its key inside the body; 60 s of Opus is far below this
DISCARD_BODY = 1024 * 1024
PUBLIC_MAX_BODY = 64 * 1024           # a watch chunk is 12 KB raw, 16 KB as base64
# Far above normal use (30 minutes of recording is 5 to 15 MB); config.json can change the last three.
PUBLIC_LIMITS = Limits(staged=512 * 2 ** 20, daily_bytes=1024 * 2 ** 20, daily_seconds=12 * 3600, total_bytes=50 * 2 ** 30)
HEADER_SECONDS = 15    # to send the request line and headers
BODY_SECONDS = 120     # to send the body
SOCKET_SECONDS = 30    # longest silence on a connection
MAX_CONNECTIONS = 48
BAD_TOKEN_DELAY = 1.0
BAD_TOKEN_WAITERS = 8
ANONYMOUS_PER_SECOND = 10  # requests without the token on the internet-facing port, after a burst of 40
ANONYMOUS_BURST = 40
VERSION = "0.1.0"
DUDU_NAME = re.compile(r"record_(\d{8})_(\d{6})")


STATUS = {"RID_CONFLICT": 409, "TOO_LARGE": 413, "STAGING_FULL": 507, "STORAGE_LIMIT": 507, "DAILY_LIMIT": 507}


class Dropped(ConnectionError):
    """Close without an answer, and without leaving a port reserved."""


class App:
    """Two secrets: the upload token is built into the watch app (and therefore also
    uploaded to Zepp by `zeus preview`), so it can only add recordings. Reading the
    journal needs the read token, which stays on the Mac and the iPhone."""

    def __init__(self, store: Store, upload_token: str, read_token: str, worker=None, upload_only: bool = False,
                 limits: Limits = PUBLIC_LIMITS):
        self.limits = limits if upload_only else None
        self.upload_only = upload_only
        self._lock = threading.Lock()
        self._budget, self._budget_at = float(ANONYMOUS_BURST), time.monotonic()
        self._penalty = threading.BoundedSemaphore(BAD_TOKEN_WAITERS)
        self.store = store
        self.upload_token = upload_token
        self.read_token = read_token
        self.worker = worker

    def _valid(self, presented: str, scope: str) -> bool:
        if self.upload_only:
            ok = [self.upload_token] if scope == "upload" else []
        else:
            ok = [self.read_token] if scope == "read" else [self.upload_token, self.read_token]
        # bytes, because compare_digest raises on non-ASCII text
        got = presented.encode("utf-8", "surrogatepass")
        return any(t and hmac.compare_digest(got, t.encode("utf-8")) for t in ok)

    def allow_anonymous(self) -> bool:
        """Is there budget left for a request without a valid token? Every connection closed normally keeps one
        of the computer's 16,000 or so temporary ports busy for minutes, so a flood of quick answers could
        cut off all its other connections."""
        with self._lock:
            now = time.monotonic()
            self._budget = min(ANONYMOUS_BURST, self._budget + (now - self._budget_at) * ANONYMOUS_PER_SECOND)
            self._budget_at = now
            if self._budget < 1:
                return False
            self._budget -= 1
            return True

    def slow_down(self) -> None:
        """Called after a wrong token. Behind a tunnel every client has the same address, so nobody is
        ever locked out: a wrong guess just waits, and a right token never does. Too many at once are dropped."""
        if not self._penalty.acquire(blocking=False):
            raise Dropped("too many wrong tokens")
        try:
            time.sleep(BAD_TOKEN_DELAY)
        finally:
            self._penalty.release()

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
        server_version = "ThoughtBand"
        sys_version = ""
        timeout = SOCKET_SECONDS

        def log_message(self, fmt, *args):
            line = "%s %s" % (self.address_string(), fmt % args)
            log.info("%s", "".join(c if c.isprintable() else "?" for c in line)[:500])

        def _send(self, code: int, obj: Any, ctype: str = "application/json") -> None:
            data = obj if isinstance(obj, bytes) else json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _length(self) -> int:
            try:
                return int(self.headers.get("Content-Length") or 0)
            except ValueError:
                raise StoreError("BAD_BODY_SIZE")

        def _body(self, limit: int) -> Dict[str, Any]:
            n = self._length()
            if n <= 0 or n > limit:
                if n <= DISCARD_BODY:
                    self._discard(n)
                raise StoreError("BAD_BODY_SIZE")
            self.server.set_deadline(self.connection, BODY_SECONDS)
            raw = self.rfile.read(n)
            self.server.set_deadline(self.connection, None)
            if len(raw) != n:
                raise ConnectionError("client stopped after %d of %d bytes" % (len(raw), n))
            try:
                obj = json.loads(raw.decode("utf-8"))
            except (ValueError, RecursionError):
                raise StoreError("BAD_JSON")
            if not isinstance(obj, dict):
                raise StoreError("BAD_JSON")
            return obj

        def _discard(self, n: int) -> None:
            """Read and drop a body that will not be used: closing with unread data can reset the connection
            before the client sees the answer."""
            self.server.set_deadline(self.connection, HEADER_SECONDS)
            while n > 0:
                got = len(self.rfile.read(min(n, 65536)))
                if not got:
                    break
                n -= got
            self.server.set_deadline(self.connection, None)

        def _refuse(self, code: int, error: str) -> None:
            """Answer without using the body."""
            try:
                n = self._length()
            except StoreError:
                n = 0
            if n <= PUBLIC_MAX_BODY:
                self._discard(n)
            if code == 401:
                app.slow_down()
            self._send(code, {"ok": False, "error": error})

        def _guard(self, what) -> None:
            """Never leave the client hanging without an answer."""
            path = urlparse(self.path).path[:80]
            try:
                try:
                    if app.upload_only and not app.authorized(self, "upload") and not app.allow_anonymous():
                        raise Dropped("too many requests without the token")
                    what()
                except (ConnectionError, TimeoutError, socket.timeout):
                    raise
                except StoreError as e:
                    log.warning("%s rejected: %s %s", ascii(path), e.code, e)
                    status = STATUS.get(e.code, 400)
                    self._send(status, {"ok": False, "error": e.code, "detail": str(e)})
                except (binascii.Error, ValueError, TypeError, OverflowError) as e:
                    self._send(400, {"ok": False, "error": "BAD_REQUEST", "detail": str(e)[:200]})
                except Exception as e:
                    if self.connection.fileno() == -1:
                        raise ConnectionError("dropped for being too slow")
                    log.exception("unhandled error on %s", ascii(path))
                    full = is_disk_full(e)
                    self._send(507 if full else 500, {"ok": False, "error": "DISK_FULL" if full else "SERVER_ERROR"})
            except (ConnectionError, TimeoutError, socket.timeout) as e:
                if isinstance(e, Dropped):
                    _reset(self.connection)
                else:
                    log.info("connection lost on %s: %s", ascii(path), e)
                self.close_connection = True

        def do_GET(self):
            self.server.set_deadline(self.connection, None)
            self._guard(self._get)

        def do_POST(self):
            self.server.set_deadline(self.connection, None)
            self._guard(self._post)

        def _get(self):
            u = urlparse(self.path)
            if u.path == "/health":
                return self._send(200, {"ok": True, "service": "thought-band", "version": VERSION})
            if app.upload_only:
                return self._send(404, {"ok": False, "error": "NOT_FOUND"})
            if not app.authorized(self, "read"):
                if self.headers.get("Authorization"):
                    app.slow_down()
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
                return self._send(200, entries(app.store, parse_qs(u.query)))
            if u.path == "/":
                return self._send(200, render_timeline(app.store).encode("utf-8"),
                                  "text/html; charset=utf-8")
            return self._send(404, {"ok": False, "error": "NOT_FOUND"})

        def _post(self):
            path = urlparse(self.path).path
            if path not in ("/v1/chunk", "/v1/commit") and (app.upload_only or path != "/upload"):
                return self._refuse(404, "NOT_FOUND")
            # The token is checked before the body is read, except for DuDu, whose key is in the body.
            by_header = app.authorized(self, "upload")
            if not by_header and path != "/upload":
                return self._refuse(401, "UNAUTHORIZED")
            body = self._body(PUBLIC_MAX_BODY if app.upload_only else MAX_BODY if by_header else UNAUTH_UPLOAD_BODY)
            if not by_header and not app.authorized(self, "upload", body):
                app.slow_down()
                return self._send(401, {"ok": False, "error": "UNAUTHORIZED"})
            if path == "/upload":
                return self._send(200, dudu_upload(app, body))
            if path == "/v1/chunk":
                data = base64.b64decode(body.get("data") or "", validate=True)
                return self._send(200, app.store.put_chunk(
                    body.get("rid"), body.get("idx"), body.get("total"), data, limits=app.limits))
            meta = body.get("meta") if isinstance(body.get("meta"), dict) else {}
            res = app.store.commit(body.get("rid"), int(body.get("total")), int(body.get("size")),
                                   body.get("crc32"), meta, source=meta.get("source") or "bip6", limits=app.limits)
            log.info("committed %s (%d bytes, already=%s)", res["rid"], res["bytes"], res["already_committed"])
            app.kick()
            return self._send(200, res)

    if app.upload_only:
        def not_found(self):
            self.server.set_deadline(self.connection, None)
            self._guard(lambda: self._refuse(404, "NOT_FOUND"))
        for method in ("HEAD", "PUT", "DELETE", "PATCH", "OPTIONS"):
            setattr(Handler, "do_" + method, not_found)

    return Handler


def entries(store: Store, q: Dict[str, list]) -> Dict[str, Any]:
    def number(name: str) -> Optional[int]:
        return int(q[name][0]) if name in q else None

    limit = max(1, min(number("limit") or 500, 500))
    after = number("changed_after")
    if after is None:
        rows = store.list(since_ms=number("since_ms"), limit=limit + 1)
    else:
        rows = store.changed_after(after, limit + 1)
    more, rows = len(rows) > limit, rows[:limit]
    out: Dict[str, Any] = {"ok": True, "has_more": more, "entries": [
        dict(store.entry_json(r), status=r["status"], change=r["change_seq"]) for r in rows]}
    if after is not None:
        out["next_change"] = rows[-1]["change_seq"] if rows else after
    return out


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
        day = day_of(r["local_start"], r["received_at"])
        days.setdefault(day, []).append(r)
    out = []
    for day in sorted(days, reverse=True):
        items = []
        for r in days[day]:
            t = (clean_local(r["local_start"]) or "")[11:16]
            dur = "%d:%02d" % divmod(int(r["duration_s"] or 0), 60)
            text = r["transcript"] if r["status"] == "transcribed" else "(%s%s)" % (
                r["status"], ": " + r["last_error"] if r["last_error"] else "")
            if r["status"] == "transcribed" and not (text or "").strip():
                text = "(no speech detected)"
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


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows, SO_REUSEADDR would let a second copy of the server share the port and steal requests.
    allow_reuse_address = os.name != "nt"
    allow_reuse_port = False
    request_queue_size = 128  # the default of 5 drops real requests during a burst

    def __init__(self, address: Tuple[str, int], handler, app: App):
        self.app = app
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)  # one per handler thread
        self._lock = threading.Lock()
        self._open: Dict[socket.socket, Optional[float]] = {}  # connection -> time by which it must have sent more
        super().__init__(address, handler)

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def set_deadline(self, conn, seconds: Optional[float]) -> None:
        with self._lock:
            if conn in self._open:
                self._open[conn] = time.monotonic() + seconds if seconds else None

    def process_request(self, request, client_address):
        """Start a thread, but never more than MAX_CONNECTIONS: when full, drop the connection that has been
        stalling longest, so idle ones cannot keep the watch out, and wait for its thread to end."""
        if not self._slots.acquire(blocking=False):
            with self._lock:
                waiting = [(t, c) for c, t in self._open.items() if t is not None]
                if waiting:
                    victim = min(waiting, key=lambda x: x[0])[1]
                    self._open[victim] = None
                    _cut(victim)
            if not self._slots.acquire(timeout=2):
                self.shutdown_request(request)
                return
        with self._lock:
            self._open[request] = time.monotonic() + HEADER_SECONDS
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def shutdown_request(self, request):
        with self._lock:
            self._open.pop(request, None)
        super().shutdown_request(request)

    def service_actions(self):  # called by serve_forever at least twice a second
        now = time.monotonic()
        with self._lock:
            for c in [c for c, t in self._open.items() if t is not None and t < now]:
                self._open[c] = None
                _cut(c)

    def handle_error(self, request, client_address):
        e = sys.exc_info()[1]
        if isinstance(e, (ConnectionError, TimeoutError, socket.timeout)) or request.fileno() == -1:
            log.info("connection lost: %s", e)
        else:
            log.exception("error on a connection")


def _reset(conn) -> None:
    """Close at once with a reset. A normal close would keep the port reserved for minutes."""
    try:
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh" if os.name == "nt" else "ii", 1, 0))
        socket.close(conn.detach())  # detached, so later calls find an invalid socket and never a reused number
    except OSError:
        pass


def _cut(conn) -> None:
    """Make another thread's blocked read or write on this connection fail; that thread then closes it."""
    if os.name == "nt":
        _reset(conn)  # shutdown() would not wake it
        return
    try:
        conn.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def serve(store: Store, upload_token: str, read_token: str, host: str, port: int,
          worker=None, upload_only: bool = False, limits: Limits = PUBLIC_LIMITS) -> Server:
    if upload_only and (len(upload_token or "") < 20 or upload_token == read_token):
        raise ValueError("upload_port needs a long random token that differs from read_token")
    app = App(store, upload_token, read_token, worker, upload_only, limits)
    return Server((host, port), make_handler(app), app)
