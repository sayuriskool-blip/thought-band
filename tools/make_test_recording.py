#!/usr/bin/env python3
"""Make a realistic Zepp-format .opus recording on a Mac, without the watch.

macOS text-to-speech (`say`) -> 16 kHz Opus in CAF (`afconvert`) -> raw Opus packets
-> Zepp OS framing (uint32 BE size, uint32 BE field, packet), the same layout the
Bip 6 recorder writes.

  python3 tools/make_test_recording.py "I fed the cat at nine." out.opus
"""

import os
import struct
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server"))
from thoughtband.zepp_opus import wrap_packets  # noqa: E402


def caf_packets(data: bytes):
    """Return the Opus packets in a CAF file (Apple Core Audio Format)."""
    if data[:4] != b"caff":
        raise ValueError("not a CAF file")
    off, chunks = 8, {}
    while off + 12 <= len(data):
        ctype = data[off:off + 4]
        size = struct.unpack(">q", data[off + 4:off + 12])[0]
        body_end = len(data) if size == -1 else off + 12 + size
        chunks[ctype] = data[off + 12:body_end]
        off = body_end
    pakt, audio = chunks[b"pakt"], chunks[b"data"][4:]  # skip mEditCount
    n = struct.unpack(">q", pakt[:8])[0]
    pos, sizes = 24, []
    for _ in range(n):
        v = 0
        while True:
            b = pakt[pos]
            pos += 1
            v = (v << 7) | (b & 0x7F)
            if not b & 0x80:
                break
        sizes.append(v)
    out, p = [], 0
    for s in sizes:
        out.append(audio[p:p + s])
        p += s
    return out


def make(text: str, out_path: str, voice: str = "") -> int:
    with tempfile.TemporaryDirectory() as d:
        aiff = os.path.join(d, "s.aiff")
        caf = os.path.join(d, "s.caf")
        cmd = ["say", "-o", aiff] + (["-v", voice] if voice else []) + [text]
        subprocess.run(cmd, check=True)
        subprocess.run(["afconvert", "-f", "caff", "-d", "opus@16000", "-c", "1", aiff, caf], check=True)
        with open(caf, "rb") as f:
            audio = caf_packets(f.read())
    with open(out_path, "wb") as f:
        f.write(wrap_packets(audio))
    return len(audio)


if __name__ == "__main__":
    n = make(sys.argv[1], sys.argv[2])
    print("wrote %s (%d packets)" % (sys.argv[2], n))
