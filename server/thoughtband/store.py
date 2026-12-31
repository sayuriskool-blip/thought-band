"""Durable storage: staged chunks, raw recordings, SQLite index, exported entries.

Rules that protect against data loss and duplicates:
- A chunk is written to disk (tmp file + fsync + rename) before it is acknowledged.
- A recording is acknowledged to the watch only after the whole file is on disk,
  fsynced, its size (and CRC32 when sent) matches, and its row is committed.
- Commit is idempotent on the recording id (rid): a retried commit for a rid
  that is already stored returns success again, so the watch can delete safely
  even if the first acknowledgement was lost on the way back.
- Identical audio arriving under a different rid is kept but marked duplicate
  and not transcribed twice.
- An "already stored" answer is given only after re-reading the audio file and
  checking its SHA-256. If the file is gone or damaged, the chunks are taken again.
- Next to each audio file, <name>.meta.json keeps what the watch sent, so the index
  can be rebuilt from the audio folder (see reconcile).
"""

import contextlib
import datetime as _dt
import errno
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import sys
import threading
import time
import uuid
import zlib
from typing import Any, Dict, Iterator, List, NamedTuple, Optional, Tuple

from . import zepp_opus

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]

log = logging.getLogger("thoughtband.store")

# A rid becomes a folder and file name. It must start with a letter or digit
# (so never "." or "..") and not end with a dot, and must not be a Windows device name.
RID_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,78}[A-Za-z0-9_-])?")
RESERVED_RE = re.compile(r"(?:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\..*)?", re.I)
LOCAL_RE = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})"
                      r"(?:\.[0-9]+)?(?:Z|[+-][0-9]{2}:[0-9]{2})?")
TMP_RE = re.compile(r"\.[0-9a-f]{8}\.tmp$")
MAX_CHUNKS = 100000
# Refuse uploads before the disk is completely full: SQLite and the logs need room too.
MIN_FREE_BYTES = 200 * 1024 * 1024
# The watch stops at 30 minutes, about 5 to 15 MB. Larger files are refused; longer ones are kept, but
# never decoded, because decoding takes memory in proportion to the length.
MAX_RECORDING_BYTES = 64 * 1024 * 1024
MAX_RECORDING_SECONDS = 60 * 60
TOO_LONG = "longer than %d minutes; kept, not transcribed" % (MAX_RECORDING_SECONDS // 60)
STAGING_DAYS = 7  # an upload nobody continued; the watch still has the file and sends it again
BLOCK = 4096  # a small file takes at least this much disk
CONFLICT = "conflict"  # marker file in incoming/<rid>/, see Store.commit
EPOCH = _dt.datetime(1970, 1, 1, tzinfo=_dt.timezone.utc)

SCHEMA = """
CREATE TABLE IF NOT EXISTS recordings (
  rid TEXT PRIMARY KEY,
  source TEXT NOT NULL,
  started_utc_ms INTEGER,
  ended_utc_ms INTEGER,
  tz_offset_min INTEGER,
  local_start TEXT,
  duration_s REAL,
  bytes INTEGER NOT NULL,
  sha256 TEXT NOT NULL,
  raw_path TEXT NOT NULL,
  received_at TEXT NOT NULL,
  meta_json TEXT,
  status TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  next_attempt_at REAL NOT NULL DEFAULT 0,
  last_error TEXT,
  transcript TEXT,
  transcript_json TEXT,
  model TEXT,
  transcribed_at TEXT,
  exported_at TEXT,
  change_seq INTEGER
);
CREATE INDEX IF NOT EXISTS idx_rec_sha ON recordings(sha256);
CREATE INDEX IF NOT EXISTS idx_rec_status ON recordings(status, next_attempt_at);
CREATE INDEX IF NOT EXISTS idx_rec_started ON recordings(started_utc_ms);
"""
# Every insert or update a reader can see gets the next number, so a reader can ask for "what changed since".
NEXT_SEQ = "(SELECT COALESCE(MAX(change_seq), 0) + 1 FROM recordings)"


class StoreError(Exception):
    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


def utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


def _sync_fd(fd: int) -> None:
    """Force a file to the disk itself. On macOS fsync() only reaches the drive's cache."""
    if fcntl is not None and hasattr(fcntl, "F_FULLFSYNC"):
        try:
            fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
            return
        except OSError:  # not supported by this file system
            pass
    os.fsync(fd)


def _sync_dir(path: str) -> None:
    if os.name == "nt":
        return  # Windows cannot open folders this way; _replace writes the rename through instead
    fd = os.open(path, os.O_RDONLY)
    try:
        _sync_fd(fd)
    finally:
        os.close(fd)


def _replace(src: str, dst: str) -> None:
    """Atomic rename. On Windows, wait until the rename itself is on disk."""
    if os.name != "nt":
        os.replace(src, dst)
        return
    import ctypes
    from ctypes import wintypes
    move = ctypes.WinDLL("kernel32", use_last_error=True).MoveFileExW
    move.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
    move.restype = wintypes.BOOL
    for attempt in range(6):
        if move(src, dst, 0x1 | 0x8):  # REPLACE_EXISTING | WRITE_THROUGH
            return
        err = ctypes.get_last_error()
        if err not in (5, 32) or attempt == 5:  # access denied / in use: often a virus scanner, briefly
            raise ctypes.WinError(err)
        time.sleep(0.05 * 2 ** attempt)


def _make_dirs(path: str) -> None:
    """makedirs, with every new folder's entry in its parent made durable too."""
    if os.path.isdir(path):
        return
    parent = os.path.dirname(path)
    _make_dirs(parent)
    try:
        os.mkdir(path)
    except FileExistsError:
        return
    _sync_dir(parent)


def _fsync_write(path: str, data: bytes) -> None:
    # Unique temporary name: the phone may send the same chunk twice at the same time.
    tmp = "%s.%s.tmp" % (path, uuid.uuid4().hex[:8])
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            _sync_fd(f.fileno())
        _replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise
    _sync_dir(os.path.dirname(path))


def is_disk_full(e: BaseException) -> bool:
    if isinstance(e, OSError):
        return e.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC))
    return isinstance(e, sqlite3.OperationalError) and "full" in str(e)


def _from_ms(ms: int, tz: _dt.tzinfo) -> Optional[_dt.datetime]:
    # Not fromtimestamp(): that fails on Windows before 1970.
    try:
        return (EPOCH + _dt.timedelta(milliseconds=ms)).astimezone(tz).replace(microsecond=0)
    except (OverflowError, ValueError, OSError):
        return None


def local_iso(utc_ms: Optional[int], tz_offset_min: Optional[int]) -> Optional[str]:
    if utc_ms is None or tz_offset_min is None:
        return None
    d = _from_ms(utc_ms, _dt.timezone(_dt.timedelta(minutes=tz_offset_min)))
    return d.isoformat() if d else None


def clean_local(v: Any) -> Optional[str]:
    """The watch's local time if it really is one. It names folders, so nothing else may pass."""
    m = LOCAL_RE.fullmatch(v) if isinstance(v, str) else None
    if not m:
        return None
    try:
        _dt.datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None
    return v


def day_of(local_start: Optional[str], received_at: Optional[str]) -> str:
    """Local calendar day a recording belongs to: the day it started, else the day it arrived."""
    local = clean_local(local_start)
    if local:
        return local[:10]
    try:
        got = _dt.datetime.fromisoformat(received_at or "")
    except ValueError:
        got = _dt.datetime.now(_dt.timezone.utc)
    return got.astimezone().date().isoformat()


def clean_times(meta: Dict[str, Any]) -> Tuple[Dict[str, Any], Optional[int], Optional[int], Optional[int], Optional[str]]:
    """(meta, start ms, end ms, zone offset, local start) from untrusted metadata."""
    started = _ms_or_none(meta.get("utcMs"))
    ended = _ms_or_none(meta.get("endUtcMs"))
    tz = _int_or_none(meta.get("tzMin"))
    if tz is not None and abs(tz) > 14 * 60:
        tz = None
    local = clean_local(meta.get("local"))
    if started is not None and tz is None and local is None:
        # Watch metadata lost: use this computer's zone rather than filing by UTC day.
        try:
            offset = (EPOCH + _dt.timedelta(milliseconds=started)).astimezone().utcoffset()
            tz = int(offset.total_seconds() // 60) if offset is not None else None
        except (OverflowError, ValueError, OSError):
            tz = None
        if tz is not None:
            meta = dict(meta, tzMin=tz, tzAssumed=True)
    return meta, started, ended, tz, local or local_iso(started, tz)


class Limits(NamedTuple):
    """What the internet-facing port may use."""
    staged: int
    daily_bytes: int      # in any 24 hours; every recording counts as at least 1 MB
    daily_seconds: float
    total_bytes: int      # all recordings together


class Store:
    def __init__(self, data_dir: str):
        self.data_dir = data_dir = os.path.abspath(data_dir)
        self.incoming = os.path.join(data_dir, "incoming")
        self.audio = os.path.join(data_dir, "audio")
        self.journal = os.path.join(data_dir, "journal")
        for d in (self.incoming, self.audio, os.path.join(self.journal, "entries")):
            _make_dirs(d)
        self.db_path = os.path.join(data_dir, "thoughtband.sqlite3")
        self._lock = threading.RLock()
        self._staged: Optional[Dict[str, List[float]]] = None  # rid -> [bytes, time of last chunk]
        self._expire_at = 0.0
        with self._conn() as c:
            c.executescript(SCHEMA)
            if "change_seq" not in [r["name"] for r in c.execute("PRAGMA table_info(recordings)")]:
                c.execute("ALTER TABLE recordings ADD COLUMN change_seq INTEGER")  # data from version 0.1
            c.execute("UPDATE recordings SET change_seq=rowid WHERE change_seq IS NULL")
            c.execute("CREATE INDEX IF NOT EXISTS idx_rec_seq ON recordings(change_seq)")
        if os.name != "nt":  # health data: this user only
            for p, mode in ((data_dir, 0o700), (self.db_path, 0o600)):
                try:
                    os.chmod(p, mode)
                except OSError as e:
                    log.warning("could not restrict access to %s: %s", p, e)

    @contextlib.contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        """One transaction on a connection that is really closed afterwards
        (sqlite3's own `with` only commits, leaving the file open until garbage collection)."""
        c = sqlite3.connect(self.db_path, timeout=30)
        try:
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=FULL")
            c.execute("PRAGMA fullfsync=ON")  # only has an effect on macOS
            with c:
                yield c
        finally:
            c.close()

    def _inside(self, base: str, *parts: str) -> str:
        """Join, refusing any result that is not strictly below base."""
        path = os.path.abspath(os.path.join(base, *parts))
        root = os.path.normcase(os.path.abspath(base)) + os.sep
        if not os.path.normcase(path).startswith(root):
            raise StoreError("BAD_PATH")
        return path

    def _check_space(self) -> None:
        if shutil.disk_usage(self.data_dir).free < MIN_FREE_BYTES:
            raise OSError(errno.ENOSPC, "less than %d MB free" % (MIN_FREE_BYTES // 2 ** 20))

    # ---------- chunked upload ----------

    def _check_rid(self, rid: str) -> None:
        if not isinstance(rid, str) or not RID_RE.fullmatch(rid) or RESERVED_RE.fullmatch(rid):
            raise StoreError("BAD_RID")

    def get(self, rid: str) -> Optional[Dict[str, Any]]:
        with self._conn() as c:
            row = c.execute("SELECT * FROM recordings WHERE rid=?", (rid,)).fetchone()
        return dict(row) if row else None

    def put_chunk(self, rid: str, idx: int, total: int, data: bytes,
                  limits: Optional[Limits] = None) -> Dict[str, Any]:
        self._check_rid(rid)
        if not (isinstance(idx, int) and isinstance(total, int) and 0 <= idx < total <= MAX_CHUNKS):
            raise StoreError("BAD_CHUNK_INDEX")
        with self._lock:  # so a late duplicate cannot recreate a folder commit just removed
            d = self._inside(self.incoming, rid)
            existing = self.get(rid)
            if existing and not os.path.exists(os.path.join(d, CONFLICT)) and self._verified(existing) is not None:
                # Already committed: the watch is re-sending after a lost ack.
                return {"ok": True, "rid": rid, "idx": idx, "already_committed": True}
            self._check_space()
            path = os.path.join(d, "%06d.part" % idx)
            try:
                replaced = max(BLOCK, os.path.getsize(path))
            except OSError:
                replaced = 0
            staging = self._staging()
            mine = staging.get(rid, [BLOCK, 0])[0] - replaced + max(BLOCK, len(data))
            if mine > MAX_RECORDING_BYTES + BLOCK:
                raise StoreError("TOO_LARGE")
            if limits:
                self._check_quota(limits, 0, 0)
                self._make_room(rid, mine, limits.staged)
            _make_dirs(d)
            staging[rid] = [mine, time.time()]
            _fsync_write(path, data)
        return {"ok": True, "rid": rid, "idx": idx}

    def commit(self, rid: str, total: int, size: int, crc32: Optional[int],
               meta: Dict[str, Any], source: str = "watch", limits: Optional[Limits] = None) -> Dict[str, Any]:
        self._check_rid(rid)
        if size > MAX_RECORDING_BYTES:
            raise StoreError("TOO_LARGE")
        if size == 0:
            # The watch reports 0 when it cannot read a file, so never confirm (= delete) that.
            raise StoreError("EMPTY_AUDIO")
        if not (0 < total <= MAX_CHUNKS and size > 0):
            raise StoreError("BAD_CHUNK_INDEX")
        if crc32 is not None:
            crc32 = int(crc32) & 0xFFFFFFFF
        with self._lock:
            d = self._inside(self.incoming, rid)
            existing = self.get(rid)
            intact = False
            for row in self._versions(rid) if existing else []:
                stored = self._verified(row)
                if stored is None:
                    continue
                intact = intact or row["rid"] == rid
                if len(stored) == size and (crc32 is None or zlib.crc32(stored) == crc32):
                    self._drop_staged(rid)
                    return self._ack(row, already=True, rid=rid)
            try:
                data = self._assemble(d, total, size, crc32)
            except StoreError:
                if not intact:
                    raise
                # Different audio under a stored rid (e.g. the file grew after a lost ack). Its chunks
                # were skipped as "already committed"; the marker makes the next sync's chunks count.
                _make_dirs(d)
                _fsync_write(os.path.join(d, CONFLICT), b"")
                self._staging().setdefault(rid, [2 * BLOCK, time.time()])
                raise StoreError("RID_CONFLICT", "rid stored with different audio; sync again to keep both")
            sha = hashlib.sha256(data).hexdigest()
            same = [v for v in self._versions(rid) if v["sha256"] == sha] if existing else []
            if same:  # known, but its file was missing or damaged
                row = same[0]
                self._restore(row, data)
            else:
                if limits:
                    try:
                        seconds, _, too_long = zepp_opus.measure(data, MAX_RECORDING_SECONDS)
                    except zepp_opus.ZeppOpusError:
                        seconds, too_long = 0, False
                    self._check_quota(limits, size, 0 if too_long else seconds)
                row = self._store_recording("%s-%s" % (rid, sha[:8]) if existing else rid, data, meta, source)
            self._drop_staged(rid)
            return self._ack(row, already=False, rid=rid)

    def _restore(self, row: Dict[str, Any], data: bytes) -> None:
        log.warning("restored missing or damaged audio of %s", row["rid"])
        path = self._inside(self.audio, _rel(row))
        _make_dirs(os.path.dirname(path))
        _fsync_write(path, data)
        self.retry_if_untranscribed(row["rid"])

    # ---------- unfinished uploads and limits (call with the lock held) ----------

    def _staging(self) -> Dict[str, List[float]]:
        if self._staged is None:
            self._staged = {}
            for folder in os.scandir(self.incoming):
                if folder.is_dir():
                    files = [f.stat() for f in os.scandir(folder.path)]
                    self._staged[folder.name] = [BLOCK + sum(max(BLOCK, f.st_size) for f in files),
                                                 max([f.st_mtime for f in files] or [folder.stat().st_mtime])]
        return self._staged

    def _drop_staged(self, rid: str) -> None:
        shutil.rmtree(self._inside(self.incoming, rid), ignore_errors=True)
        self._staging().pop(rid, None)

    def _make_room(self, rid: str, size: float, limit: int) -> None:
        """Make room by dropping the uploads that have been quiet longest. One in progress gets a chunk every
        few seconds, so it goes last; and even then the watch still has the file and sends it again."""
        staging = self._staging()
        used = sum(v[0] for k, v in staging.items() if k != rid) + size
        if used <= limit:
            return
        for victim in sorted((k for k in staging if k != rid), key=lambda k: staging[k][1]):
            if used <= limit:
                break
            used -= staging[victim][0]
            self._drop_staged(victim)
            log.warning("staging full: dropped the unfinished upload %s", victim)
        if used > limit:
            raise StoreError("STAGING_FULL")

    def expire_staging(self) -> None:
        """Drop unfinished uploads that nobody continued for STAGING_DAYS. Looks at most once an hour."""
        now = time.time()
        with self._lock:
            if now < self._expire_at:
                return
            self._expire_at = now + 3600
            for rid in [k for k, v in self._staging().items() if v[1] < now - STAGING_DAYS * 86400]:
                self._drop_staged(rid)
                log.warning("dropped the unfinished upload %s: nothing arrived for %d days", rid, STAGING_DAYS)

    def _check_quota(self, limits: Limits, size: int, seconds: float) -> None:
        since = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=1)).replace(microsecond=0).isoformat()
        with self._conn() as c:
            total = c.execute("SELECT COALESCE(SUM(bytes), 0) FROM recordings").fetchone()[0]
            day_bytes, day_seconds = c.execute(
                """SELECT COALESCE(SUM(MAX(bytes, 1048576)), 0),
                   COALESCE(SUM(CASE WHEN status='too_long' THEN 0 ELSE duration_s END), 0)
                   FROM recordings WHERE received_at >= ?""", (since,)).fetchone()
        if total + size >= limits.total_bytes:
            raise StoreError("STORAGE_LIMIT", "all recordings together have reached upload_total_mb")
        if day_bytes + max(size, 1048576 if size else 0) > limits.daily_bytes or \
                day_seconds + seconds > limits.daily_seconds:
            raise StoreError("DAILY_LIMIT", "more arrived in 24 hours than upload_daily_mb or upload_daily_hours "
                                            "allows; if that was not you, run tb.py new-upload-token")

    def _assemble(self, d: str, total: int, size: int, crc32: Optional[int]) -> bytes:
        try:
            have = set(os.listdir(d))
        except FileNotFoundError:
            have = set()
        names = ["%06d.part" % i for i in range(total)]
        missing = [i for i, n in enumerate(names) if n not in have]
        if missing:
            raise StoreError("MISSING_CHUNKS", ",".join(str(m) for m in missing[:50]))
        parts = []
        for n in names:
            with open(os.path.join(d, n), "rb") as f:
                parts.append(f.read())
        data = b"".join(parts)
        if len(data) != size:
            raise StoreError("SIZE_MISMATCH", "got %d expected %d" % (len(data), size))
        if crc32 is not None and zlib.crc32(data) != crc32:
            raise StoreError("CRC_MISMATCH")
        return data

    def _versions(self, rid: str) -> List[Dict[str, Any]]:
        """The row for rid, then any "<rid>-<sha8>" rows made by a conflict."""
        with self._conn() as c:
            rows = c.execute(
                """SELECT * FROM recordings WHERE rid=?1 OR (length(rid)=length(?1)+9 AND substr(rid,1,length(?1)+1)=?1||'-')
                   ORDER BY length(rid)""", (rid,)).fetchall()
        return [dict(r) for r in rows if len(r["rid"]) == len(rid) or r["rid"].endswith("-" + r["sha256"][:8])]

    def _verified(self, row: Dict[str, Any]) -> Optional[bytes]:
        """The stored audio, or None if it is missing or not what was received."""
        try:
            data = self.raw_bytes(row)
        except (OSError, StoreError):
            return None
        return data if hashlib.sha256(data).hexdigest() == row["sha256"] else None

    def _ack(self, row: Dict[str, Any], already: bool, rid: Optional[str] = None) -> Dict[str, Any]:
        return {"ok": True, "rid": rid or row["rid"], "bytes": row["bytes"],
                "status": row["status"], "already_committed": already}

    def store_whole(self, rid: str, data: bytes, meta: Dict[str, Any], source: str) -> Dict[str, Any]:
        """Single-request path (DuDu-compatible uploads and manual imports)."""
        self._check_rid(rid)
        if not data:
            raise StoreError("EMPTY_AUDIO")
        with self._lock:
            sha = hashlib.sha256(data).hexdigest()
            for row in self._versions(rid):
                if row["sha256"] == sha:
                    if self._verified(row) is None:
                        self._restore(row, data)
                    return self._ack(row, already=True)
            self._check_space()
            if self.get(rid):
                rid = "%s-%s" % (rid, sha[:8])
            return self._ack(self._store_recording(rid, data, meta, source), already=False)

    def _store_recording(self, rid: str, data: bytes, meta: Dict[str, Any], source: str) -> Dict[str, Any]:
        sha = hashlib.sha256(data).hexdigest()
        with self._conn() as c:
            clash = c.execute("SELECT 1 FROM recordings WHERE rid=? COLLATE NOCASE AND rid<>?", (rid, rid)).fetchone()
        if clash:  # "TB-1" and "tb-1" are one file name on Windows and usually on macOS
            rid = "%s-%s" % (rid, sha[:8])
        received_at = utc_now_iso()
        meta, _, _, _, local_start = clean_times(meta)
        day = day_of(local_start, received_at)
        folder = self._inside(self.audio, day[:4], day[5:7])
        name = rid
        path = self._inside(folder, name + ".zopus")
        if os.path.exists(path):
            with open(path, "rb") as f:
                if f.read() != data:  # a file the index does not know: keep it
                    name = "%s-%s" % (rid, sha[:8])
                    path = self._inside(folder, name + ".zopus")
        _make_dirs(folder)
        sidecar = {"rid": rid, "source": source, "received_at": received_at, "meta": meta}
        _fsync_write(self._inside(folder, name + ".meta.json"), json.dumps(sidecar, sort_keys=True).encode("utf-8"))
        _fsync_write(path, data)
        return self._insert(rid, data, meta, source, "/".join((day[:4], day[5:7], name + ".zopus")), received_at)

    def _insert(self, rid: str, data: bytes, meta: Dict[str, Any], source: Any, rel: str,
                received_at: str) -> Dict[str, Any]:
        sha = hashlib.sha256(data).hexdigest()
        source = source[:40] if isinstance(source, str) and source else "unknown"
        meta, started, ended, tz, local_start = clean_times(meta)
        try:
            duration, trailing, too_long = zepp_opus.measure(data, MAX_RECORDING_SECONDS)
            if trailing:
                meta = dict(meta, droppedTrailingBytes=trailing)
        except zepp_opus.ZeppOpusError as e:
            duration, too_long = None, False
            meta = dict(meta, parseError=str(e))
        dup = None
        with self._conn() as c:
            same = [dict(r) for r in c.execute(
                "SELECT * FROM recordings WHERE sha256=? AND rid<>? ORDER BY status='duplicate', rowid", (sha, rid))]
        for r in same:
            if r["status"] == "transcribed" or self._verified(r) is not None:
                dup = r["rid"]
                break
        status = "duplicate" if dup else "too_long" if too_long else "received" if duration else "unparseable"
        if dup:
            meta = dict(meta, duplicateOf=dup)
        try:
            with self._conn() as c:
                c.execute(
                    """INSERT INTO recordings (rid, source, started_utc_ms, ended_utc_ms, tz_offset_min,
                       local_start, duration_s, bytes, sha256, raw_path, received_at, meta_json, status, last_error, change_seq)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,""" + NEXT_SEQ + ")",
                    (rid, source, started, ended, tz, local_start, duration, len(data), sha, rel,
                     received_at, json.dumps(meta, sort_keys=True), status, TOO_LONG if status == "too_long" else None))
        except sqlite3.IntegrityError:  # another process (tb.py import) stored the same recording
            row = self.get(rid)
            if not row or row["sha256"] != sha:
                raise
        return self.get(rid)

    # ---------- startup check: do the index and the files agree? ----------

    def reconcile(self) -> Dict[str, int]:
        """Index audio files that have no row (crash between file and row, lost or restored database),
        report rows whose file is missing, and clear staging left behind by a finished commit."""
        with self._conn() as c:
            rows = {r["rid"]: dict(r) for r in c.execute("SELECT * FROM recordings")}
        known = {os.path.normcase(os.path.normpath(_rel(r))) for r in rows.values()}
        out = {"adopted": 0, "missing": 0}
        with self._lock:
            for folder, _, names in os.walk(self.audio):
                for n in sorted(names):
                    rel = os.path.relpath(os.path.join(folder, n), self.audio)
                    if TMP_RE.search(n):  # a write cut off by a crash
                        os.remove(os.path.join(folder, n))
                    elif n.endswith(".zopus") and os.path.normcase(rel) not in known:
                        try:
                            out["adopted"] += self._adopt(rel)
                        except Exception as e:  # one bad file must not stop the server from starting
                            log.error("could not index %s: %s", rel, e)
            for r in rows.values():
                try:
                    size = os.path.getsize(self._inside(self.audio, _rel(r)))
                except (OSError, StoreError):
                    size = -1
                if size != r["bytes"]:
                    out["missing"] += 1
                    log.error("audio of %s (%s) is %s", r["rid"], r["status"],
                              "missing" if size < 0 else "damaged")
            for rid in os.listdir(self.incoming):
                if rid in rows and not os.path.exists(os.path.join(self.incoming, rid, CONFLICT)) \
                        and self._verified(rows[rid]) is not None:
                    self._drop_staged(rid)
        self.expire_staging()
        return out

    def _adopt(self, rel: str) -> int:
        path = os.path.join(self.audio, rel)
        with open(path, "rb") as f:
            data = f.read()
        info: Dict[str, Any] = {}
        try:
            with open(path[:-len(".zopus")] + ".meta.json", encoding="utf-8") as f:
                info = json.load(f)
        except (OSError, ValueError):
            pass  # stored by version 0.1
        name = os.path.basename(rel)[:-len(".zopus")]
        rid = str(info.get("rid") or name)
        self._check_rid(rid[:-9] if re.fullmatch(r".{72,80}-[0-9a-f]{8}", rid) else rid)  # a conflict's second version
        existing = self.get(rid)
        if existing:
            sha = hashlib.sha256(data).hexdigest()
            if existing["sha256"] == sha:
                return 0
            rid = "%s-%s" % (rid, sha[:8])
            if self.get(rid):
                return 0
        meta = info.get("meta")
        if not isinstance(meta, dict):
            m = re.match(r"(?:tb|sim|import)-([0-9]{10,14})", rid)
            meta = {"utcMs": int(m.group(1))} if m else {}
        received = info.get("received_at") or _dt.datetime.fromtimestamp(
            os.path.getmtime(path), _dt.timezone.utc).replace(microsecond=0).isoformat()
        self._insert(rid, data, dict(meta, recoveredFromFile=True), info.get("source") or "recovered",
                     rel.replace(os.sep, "/"), received)
        log.warning("indexed %s, which was on disk but not in the database", rid)
        return 1

    # ---------- transcription queue ----------

    # There is no "processing" state: a row stays 'received' or 'failed' until the transcript is saved,
    # so a crash at any point just means it is tried again. Failures never stop being retried.
    # Order: by arrival, never by the date a recording claims; ones that failed before come after new ones.

    def due_for_transcription(self, limit: int = 5) -> List[Dict[str, Any]]:
        with self._conn() as c:
            rows = c.execute(
                """SELECT * FROM recordings WHERE status IN ('received','failed')
                   AND next_attempt_at <= ? ORDER BY attempts > 0, received_at, rowid LIMIT ?""",
                (time.time(), limit)).fetchall()
        return [dict(r) for r in rows]

    def mark_transcribed(self, rid: str, text: str, raw_json: Dict[str, Any], model: str) -> None:
        with self._conn() as c:
            c.execute(
                """UPDATE recordings SET status='transcribed', transcript=?, transcript_json=?,
                   model=?, transcribed_at=?, last_error=NULL,
                   exported_at=NULL, change_seq=""" + NEXT_SEQ + " WHERE rid=?",
                (text, json.dumps(raw_json), model, utc_now_iso(), rid))

    def mark_failed(self, rid: str, error: str, count_attempt: bool = True, delay: Optional[float] = None,
                    max_delay: float = 6 * 3600) -> None:
        """Try again later: after `delay` seconds, else 1 min doubling with each attempt up to max_delay."""
        with self._conn() as c:
            row = c.execute("SELECT attempts FROM recordings WHERE rid=?", (rid,)).fetchone()
            attempts = (row["attempts"] if row else 0) + (1 if count_attempt else 0)
            if delay is None:
                delay = min(max_delay, 30 * (2 ** min(attempts, 20)))
            c.execute(
                """UPDATE recordings SET status='failed', attempts=?, next_attempt_at=?, last_error=?,
                   change_seq=""" + NEXT_SEQ + " WHERE rid=?", (attempts, time.time() + delay, error[:2000], rid))

    def mark_too_long(self, rid: str) -> None:
        with self._conn() as c:
            c.execute("UPDATE recordings SET status='too_long', last_error=?, change_seq=" + NEXT_SEQ
                      + " WHERE rid=?", (TOO_LONG, rid))

    def retry(self, rid: str) -> bool:
        with self._conn() as c:
            return c.execute("UPDATE recordings SET status='received', attempts=0, next_attempt_at=0, change_seq="
                             + NEXT_SEQ + " WHERE rid=?", (rid,)).rowcount > 0

    def retry_if_untranscribed(self, rid: str) -> None:
        with self._conn() as c:
            c.execute("UPDATE recordings SET next_attempt_at=0 WHERE rid=? AND status='failed'", (rid,))

    def pending_exports(self, limit: int = 50) -> List[Dict[str, Any]]:
        """Transcribed, but the journal file was not written (crash or disk error in between)."""
        with self._conn() as c:
            return [dict(r) for r in c.execute(
                "SELECT * FROM recordings WHERE status='transcribed' AND exported_at IS NULL LIMIT ?", (limit,))]

    def mark_exported(self, rid: str) -> None:
        with self._conn() as c:
            c.execute("UPDATE recordings SET exported_at=? WHERE rid=?", (utc_now_iso(), rid))

    def changed_after(self, seq: int, limit: int = 500) -> List[Dict[str, Any]]:
        """Rows added or updated after change number seq, oldest change first."""
        with self._conn() as c:
            return [dict(r) for r in c.execute(
                "SELECT * FROM recordings WHERE change_seq > ? ORDER BY change_seq LIMIT ?", (seq, limit))]

    def list(self, since_ms: Optional[int] = None, limit: int = 500) -> List[Dict[str, Any]]:
        with self._conn() as c:
            rows = c.execute(
                """SELECT * FROM recordings WHERE (? IS NULL OR started_utc_ms >= ?)
                   ORDER BY started_utc_ms DESC LIMIT ?""", (since_ms, since_ms, limit)).fetchall()
        return [dict(r) for r in rows]

    def counts(self) -> Dict[str, int]:
        with self._conn() as c:
            return {r["status"]: r["n"] for r in
                    c.execute("SELECT status, COUNT(*) n FROM recordings GROUP BY status")}

    def raw_bytes(self, row: Dict[str, Any]) -> bytes:
        with open(self._inside(self.audio, _rel(row)), "rb") as f:
            return f.read()

    # ---------- export (what the iPhone app reads) ----------

    def entry_json(self, row: Dict[str, Any]) -> Dict[str, Any]:
        segments = []
        raw: Dict[str, Any] = {}
        if row.get("transcript_json"):
            try:
                raw = json.loads(row["transcript_json"])
                for s in raw.get("segments") or []:
                    seg = {"start": round(s.get("start") or 0, 2),
                           "end": round(s.get("end") or 0, 2),
                           "text": s.get("text") or ""}
                    if _doubtful(s):
                        seg["maybe_not_speech"] = True
                    segments.append(seg)
            except (ValueError, TypeError, AttributeError):
                pass
        out = {
            "schema": 1,
            "id": row["rid"],
            "source": row["source"],
            "recorded_at_utc": _iso_from_ms(row["started_utc_ms"]),
            "recorded_at_local": row["local_start"],
            "tz_offset_min": row["tz_offset_min"],
            "ended_at_utc": _iso_from_ms(row["ended_utc_ms"]),
            "duration_s": round(row["duration_s"], 2) if row["duration_s"] else None,
            "received_at_utc": row["received_at"],
            "transcribed_at_utc": row["transcribed_at"],
            "model": row["model"],
            "text": row["transcript"],
            "segments": segments,
            "audio_sha256": row["sha256"],
        }
        if row["status"] == "transcribed":
            # The audio is always kept; these only say how far to trust the text.
            out["no_speech_detected"] = not (row["transcript"] or "").strip()
            out["maybe_not_speech"] = bool(segments) and all(s.get("maybe_not_speech") for s in segments)
            if raw.get("skipped"):
                out["skipped_spans"] = raw["skipped"]
        try:
            dropped = json.loads(row["meta_json"] or "{}").get("droppedTrailingBytes") or 0
        except ValueError:
            dropped = 0
        if raw.get("untranscribed"):
            out["speech_without_text"] = raw["untranscribed"]
        if dropped > 4000:  # more than one cut-off last frame
            out["unreadable_audio_bytes"] = dropped
        return out

    def export_entry(self, row: Dict[str, Any]) -> str:
        day = day_of(row["local_start"], row["received_at"])
        path = self._inside(os.path.join(self.journal, "entries"), day, row["rid"] + ".json")
        _make_dirs(os.path.dirname(path))
        data = json.dumps(self.entry_json(row), indent=2, ensure_ascii=False, sort_keys=True) + "\n"
        _fsync_write(path, data.encode("utf-8"))
        self.mark_exported(row["rid"])
        return path


def _doubtful(segment: Dict[str, Any]) -> bool:
    """Whisper invents phrases ("Thank you.") on silence and loops on noise. The words are never
    removed, only marked, because the same signs can appear on real but quiet speech."""
    return (segment.get("no_speech_prob") or 0) >= 0.6 or (segment.get("compression_ratio") or 0) > 2.4


def _rel(row: Dict[str, Any]) -> str:
    # Always "/" in new rows; accept "\\" so a data folder can move between Windows and macOS.
    return row["raw_path"].replace("\\", "/")


def _int_or_none(v: Any) -> Optional[int]:
    try:
        return int(v) if v is not None and v != "" else None
    except (TypeError, ValueError, OverflowError):
        return None


def _ms_or_none(v: Any) -> Optional[int]:
    """A UTC millisecond timestamp that is a real date (years 1 to 9999)."""
    n = _int_or_none(v)
    return n if n is not None and _iso_from_ms(n) else None


def _iso_from_ms(ms: Optional[int]) -> Optional[str]:
    d = _from_ms(ms, _dt.timezone.utc) if ms is not None else None
    return d.isoformat() if d else None
