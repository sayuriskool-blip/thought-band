#!/usr/bin/env python3
"""Stand-in for watch + phone relay: uploads a Zepp .opus file exactly as the watch app does.

  python3 tools/simulate_watch.py https://HOST TOKEN path/to/file.opus [--start ISO] [--chunk N]

Mirrors watch-app/lib/sync.js (chunking, CRC32, metadata) and
watch-app/app-side/index.js (JSON body = header fields + base64 payload).
"""

import argparse
import base64
import datetime as dt
import json
import sys
import time
import urllib.error
import urllib.request
import zlib


def relay(base: str, token: str, path: str, fields: dict, payload: bytes = b"") -> dict:
    """What the Side Service does with one watch request."""
    body = dict(fields)
    if payload:
        body["data"] = base64.b64encode(payload).decode()
    req = urllib.request.Request(base.rstrip("/") + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Authorization": "Bearer " + token})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        return json.loads(e.read() or b"{}")


def upload(base: str, token: str, rid: str, data: bytes, meta: dict, chunk: int = 16384) -> dict:
    skipped = False
    total = max(1, (len(data) + chunk - 1) // chunk)
    for i in range(total):
        r = relay(base, token, "/v1/chunk", {"rid": rid, "idx": i, "total": total}, data[i * chunk:(i + 1) * chunk])
        if not r.get("ok"):
            raise RuntimeError("chunk %d failed: %s" % (i, r))
        if r.get("already_committed"):
            skipped = True  # the watch stops reading the file here, so it has no CRC to send
            break
    res = relay(base, token, "/v1/commit", {"rid": rid, "total": total, "size": len(data),
                                            "crc32": None if skipped else zlib.crc32(data), "meta": meta})
    # The watch deletes its copy only on exactly this condition:
    res["safe_to_delete"] = bool(res.get("ok") and res.get("rid") == rid and res.get("bytes") == len(data))
    return res


def main():
    p = argparse.ArgumentParser()
    p.add_argument("base")
    p.add_argument("token")
    p.add_argument("file")
    p.add_argument("--start", help="local start time, ISO 8601 (default: now)")
    p.add_argument("--chunk", type=int, default=16384)
    a = p.parse_args()
    when = dt.datetime.fromisoformat(a.start).astimezone() if a.start else dt.datetime.now().astimezone()
    utc_ms = int(when.timestamp() * 1000)
    meta = {"utcMs": utc_ms, "tzMin": int(when.utcoffset().total_seconds() // 60),
            "local": when.replace(tzinfo=None, microsecond=0).isoformat(), "source": "simulator"}
    data = open(a.file, "rb").read()
    t = time.time()
    res = upload(a.base, a.token, "sim-%d" % utc_ms, data, meta, a.chunk)
    print(json.dumps(res), "%.2fs" % (time.time() - t))
    sys.exit(0 if res["safe_to_delete"] else 1)


if __name__ == "__main__":
    main()
