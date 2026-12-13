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
"""

import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import sqlite3
import threading
import time
import zlib
from typing import Any, Dict, List, Optional

from . import zepp_opus

RID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")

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
  exported_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_rec_sha ON recordings(sha256);
CREATE INDEX IF NOT EXISTS idx_rec_status ON recordings(status, next_attempt_at);
CREATE INDEX IF NOT EXISTS idx_rec_started ON recordings(started_utc_ms);
"""


class StoreError(Exception):
    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


def utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


def _fsync_write(path: str, data: bytes) -> None:
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    dfd = os.open(os.path.dirname(path), os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def local_iso(utc_ms: int, tz_offset_min: Optional[int]) -> Optional[str]:
    if utc_ms is None or tz_offset_min is None:
        return None
    tz = _dt.timezone(_dt.timedelta(minutes=tz_offset_min))
    return _dt.datetime.fromtimestamp(utc_ms / 1000, tz).replace(microsecond=0).isoformat()


class Store:
    def __init__(self, data_dir: str):
        self.data_dir = data_dir
        self.incoming = os.path.join(data_dir, "incoming")
        self.audio = os.path.join(data_dir, "audio")
        self.journal = os.path.join(data_dir, "journal")
        for d in (self.incoming, self.audio, os.path.join(self.journal, "entries")):
            os.makedirs(d, exist_ok=True)
        self.db_path = os.path.join(data_dir, "thoughtband.sqlite3")
        self._lock = threading.RLock()
        with self._conn() as c:
            c.executescript(SCHEMA)

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.db_path, timeout=30)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=FULL")
        return c

    # ---------- chunked upload ----------

    def _check_rid(self, rid: str) -> None:
        if not isinstance(rid, str) or not RID_RE.match(rid):
            raise StoreError("BAD_RID")

    def get(self, rid: str) -> Optional[Dict[str, Any]]:
        with self._conn() as c:
            row = c.execute("SELECT * FROM recordings WHERE rid=?", (rid,)).fetchone()
        return dict(row) if row else None

    def put_chunk(self, rid: str, idx: int, total: int, data: bytes) -> Dict[str, Any]:
        self._check_rid(rid)
        if not (isinstance(idx, int) and isinstance(total, int) and 0 <= idx < total <= 100000):
            raise StoreError("BAD_CHUNK_INDEX")
        if self.get(rid):
            # Already committed: the watch is re-sending after a lost ack.
            return {"ok": True, "rid": rid, "idx": idx, "already_committed": True}
        d = os.path.join(self.incoming, rid)
        os.makedirs(d, exist_ok=True)
        _fsync_write(os.path.join(d, "%06d.part" % idx), data)
        return {"ok": True, "rid": rid, "idx": idx}

    def commit(self, rid: str, total: int, size: int, crc32: Optional[int],
               meta: Dict[str, Any], source: str = "watch") -> Dict[str, Any]:
        self._check_rid(rid)
        with self._lock:
            existing = self.get(rid)
            if existing:
                if existing["bytes"] == size:
                    shutil.rmtree(os.path.join(self.incoming, rid), ignore_errors=True)
                    return self._ack(existing, already=True)
                raise StoreError("RID_CONFLICT", "rid stored with a different size")
            d = os.path.join(self.incoming, rid)
            parts = []
            missing = []
            for i in range(total):
                p = os.path.join(d, "%06d.part" % i)
                if os.path.exists(p):
                    with open(p, "rb") as f:
                        parts.append(f.read())
                else:
                    missing.append(i)
            if missing:
                raise StoreError("MISSING_CHUNKS", ",".join(str(m) for m in missing[:50]))
            data = b"".join(parts)
            if len(data) != size:
                raise StoreError("SIZE_MISMATCH", "got %d expected %d" % (len(data), size))
            if crc32 is not None and (zlib.crc32(data) & 0xFFFFFFFF) != (int(crc32) & 0xFFFFFFFF):
                raise StoreError("CRC_MISMATCH")
            row = self._store_recording(rid, data, meta, source)
            shutil.rmtree(d, ignore_errors=True)
            return self._ack(row, already=False)

    def _ack(self, row: Dict[str, Any], already: bool) -> Dict[str, Any]:
        return {"ok": True, "rid": row["rid"], "bytes": row["bytes"],
                "status": row["status"], "already_committed": already}

    def store_whole(self, rid: str, data: bytes, meta: Dict[str, Any], source: str) -> Dict[str, Any]:
        """Single-request path (DuDu-compatible uploads and manual imports)."""
        self._check_rid(rid)
        with self._lock:
            existing = self.get(rid)
            if existing:
                if existing["sha256"] == hashlib.sha256(data).hexdigest():
                    return self._ack(existing, already=True)
                rid = "%s-%s" % (rid, hashlib.sha256(data).hexdigest()[:8])
                existing = self.get(rid)
                if existing:
                    return self._ack(existing, already=True)
            return self._ack(self._store_recording(rid, data, meta, source), already=False)

    def _store_recording(self, rid: str, data: bytes, meta: Dict[str, Any], source: str) -> Dict[str, Any]:
        sha = hashlib.sha256(data).hexdigest()
        started = _int_or_none(meta.get("utcMs"))
        tz = _int_or_none(meta.get("tzMin"))
        ended = _int_or_none(meta.get("endUtcMs"))
        local_start = meta.get("local") or local_iso(started, tz)
        try:
            packets, trailing = zepp_opus.parse_packets(data)
            duration = zepp_opus.duration_seconds(packets)
            if trailing:
                meta = dict(meta, droppedTrailingBytes=trailing)
        except zepp_opus.ZeppOpusError as e:
            duration = None
            meta = dict(meta, parseError=str(e))
        day = (local_start or utc_now_iso())[:10]
        rel = os.path.join(day[:4], day[5:7], rid + ".zopus")
        path = os.path.join(self.audio, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        _fsync_write(path, data)
        with self._conn() as c:
            dup = c.execute("SELECT rid FROM recordings WHERE sha256=? LIMIT 1", (sha,)).fetchone()
            status = "duplicate" if dup else ("received" if duration else "unparseable")
            if dup:
                meta = dict(meta, duplicateOf=dup["rid"])
            c.execute(
                """INSERT INTO recordings (rid, source, started_utc_ms, ended_utc_ms, tz_offset_min,
                   local_start, duration_s, bytes, sha256, raw_path, received_at, meta_json, status)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (rid, source, started, ended, tz, local_start, duration, len(data), sha, rel,
                 utc_now_iso(), json.dumps(meta, sort_keys=True), status))
        return self.get(rid)

    # ---------- transcription queue ----------

    def due_for_transcription(self, limit: int = 5) -> List[Dict[str, Any]]:
        with self._conn() as c:
            rows = c.execute(
                """SELECT * FROM recordings WHERE status IN ('received','failed')
                   AND attempts < 10 AND next_attempt_at <= ? ORDER BY started_utc_ms LIMIT ?""",
                (time.time(), limit)).fetchall()
        return [dict(r) for r in rows]

    def mark_transcribed(self, rid: str, text: str, raw_json: Dict[str, Any], model: str) -> None:
        with self._conn() as c:
            c.execute(
                """UPDATE recordings SET status='transcribed', transcript=?, transcript_json=?,
                   model=?, transcribed_at=?, last_error=NULL WHERE rid=?""",
                (text, json.dumps(raw_json), model, utc_now_iso(), rid))

    def mark_failed(self, rid: str, error: str, count_attempt: bool = True) -> None:
        with self._conn() as c:
            row = c.execute("SELECT attempts FROM recordings WHERE rid=?", (rid,)).fetchone()
            attempts = (row["attempts"] if row else 0) + (1 if count_attempt else 0)
            delay = min(6 * 3600, 30 * (2 ** attempts))
            c.execute(
                """UPDATE recordings SET status='failed', attempts=?, next_attempt_at=?, last_error=?
                   WHERE rid=?""", (attempts, time.time() + delay, error[:2000], rid))

    def retry(self, rid: str) -> None:
        with self._conn() as c:
            c.execute("UPDATE recordings SET status='received', attempts=0, next_attempt_at=0 WHERE rid=?", (rid,))

    def mark_exported(self, rid: str) -> None:
        with self._conn() as c:
            c.execute("UPDATE recordings SET exported_at=? WHERE rid=?", (utc_now_iso(), rid))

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
        with open(os.path.join(self.audio, row["raw_path"]), "rb") as f:
            return f.read()

    # ---------- export (what the iPhone app reads) ----------

    def entry_json(self, row: Dict[str, Any]) -> Dict[str, Any]:
        segments = []
        if row.get("transcript_json"):
            try:
                for s in json.loads(row["transcript_json"]).get("segments") or []:
                    segments.append({"start": round(s.get("start", 0), 2),
                                     "end": round(s.get("end", 0), 2),
                                     "text": s.get("text", "")})
            except ValueError:
                pass
        return {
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

    def export_entry(self, row: Dict[str, Any]) -> str:
        day = (row["local_start"] or row["received_at"])[:10]
        path = os.path.join(self.journal, "entries", day, row["rid"] + ".json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        data = json.dumps(self.entry_json(row), indent=2, ensure_ascii=False, sort_keys=True) + "\n"
        _fsync_write(path, data.encode("utf-8"))
        self.mark_exported(row["rid"])
        return path


def _int_or_none(v: Any) -> Optional[int]:
    try:
        return int(v) if v is not None and v != "" else None
    except (TypeError, ValueError):
        return None


def _iso_from_ms(ms: Optional[int]) -> Optional[str]:
    if ms is None:
        return None
    return _dt.datetime.fromtimestamp(ms / 1000, _dt.timezone.utc).replace(microsecond=0).isoformat()
