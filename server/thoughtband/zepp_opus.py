"""Zepp OS recorder output -> standard Ogg Opus, with no native dependencies.

The Zepp OS recorder (`@zos/media` RECORDER with codec.OPUS) writes a bare
packet stream, not an Ogg file. Each packet is framed as:

    uint32 big-endian  payload length
    uint32 big-endian  per-packet field (a timestamp or flags; not needed here)
    payload            one raw Opus packet

Format as documented independently by two open-source Bip 6 projects
(lefred/bip6-ideas `server-example/zepp-opus.js` and
danielemarsico/amazfit_audio_recorder `dummy_server/opus_convert.py`).

Unlike the DuDu converter, granule positions here are computed from each
packet's TOC byte at 48 kHz, as RFC 7845 requires for Ogg Opus, so durations
are correct whatever the encoder's frame size or input rate.
"""

import struct
from typing import List, Tuple

OGG_RATE = 48000
PRE_SKIP = 312

_CRC_TABLE = []
for _i in range(256):
    _v = _i << 24
    for _ in range(8):
        _v = ((_v << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if _v & 0x80000000 else (_v << 1) & 0xFFFFFFFF
    _CRC_TABLE.append(_v)


class ZeppOpusError(ValueError):
    pass


def _ogg_crc(data: bytes) -> int:
    crc = 0
    for b in data:
        crc = ((crc << 8) ^ _CRC_TABLE[((crc >> 24) & 0xFF) ^ b]) & 0xFFFFFFFF
    return crc


def parse_packets(data: bytes, strict: bool = False) -> Tuple[List[bytes], int]:
    """Return (packets, trailing_bytes).

    A recording cut off mid-write (watch app killed, battery died) leaves a
    partial last frame. In non-strict mode that tail is dropped and reported
    instead of failing the whole recording. A zero-length frame carries no
    audio and is skipped; what follows it is kept.
    """
    packets = []
    off = 0
    end = 0  # just after the last frame that had audio
    n = len(data)
    while off + 8 <= n:
        size = struct.unpack_from(">I", data, off)[0]
        if size == 0:
            off += 8
            continue
        if size > 1275 * 3 or off + 8 + size > n:
            break
        packets.append(bytes(data[off + 8: off + 8 + size]))
        off += 8 + size
        end = off
    trailing = n - end
    if strict and trailing:
        raise ZeppOpusError("%d trailing bytes after last packet" % trailing)
    if not packets:
        raise ZeppOpusError("no Zepp Opus packets found")
    return packets, trailing


def measure(data: bytes, max_seconds: float) -> Tuple[float, int, bool]:
    """(seconds, trailing bytes, too long?) without decoding and without keeping the packets.

    A few bytes can claim a tenth of a second, so size says little about how much memory decoding
    needs. Stops at the limit, where the seconds are then only "at least"."""
    limit = max_seconds * OGG_RATE
    max_packets = max_seconds * 400  # 2.5 ms, the shortest there is; also bounds frames claiming 0 ms
    off = end = samples = count = 0
    n = len(data)
    while off + 8 <= n:
        size = struct.unpack_from(">I", data, off)[0]
        if size > 1275 * 3 or off + 8 + size > n:
            break
        if size:
            samples += samples_per_packet(data[off + 8: off + 10] if size > 1 else data[off + 8: off + 9])
            count += 1
            end = off + 8 + size
            if samples > limit or count > max_packets:
                return samples / OGG_RATE, 0, True
        off += 8 + size
    if not count:
        raise ZeppOpusError("no Zepp Opus packets found")
    return samples / OGG_RATE, n - end, False


def samples_per_packet(packet: bytes) -> int:
    """Samples at 48 kHz in one Opus packet (RFC 6716 section 3.1)."""
    toc = packet[0]
    config = toc >> 3
    if config < 12:  # SILK: 10, 20, 40, 60 ms
        frame = (480, 960, 1920, 2880)[config & 3]
    elif config < 16:  # Hybrid: 10, 20 ms
        frame = (480, 960)[config & 1]
    else:  # CELT: 2.5, 5, 10, 20 ms
        frame = (120, 240, 480, 960)[config & 3]
    code = toc & 3
    if code == 0:
        count = 1
    elif code in (1, 2):
        count = 2
    else:
        count = (packet[1] & 0x3F) if len(packet) > 1 else 1
    return frame * count


def split(packets: List[bytes], max_seconds: float, max_bytes: int) -> List[List[bytes]]:
    """Cut a very long recording into pieces that fit both limits.

    Cuts are made where the packets are smallest for half a second, within the last minute
    of each piece: the encoder spends the fewest bytes on pauses, so words are rarely split."""
    pieces, start = [], 0
    while start < len(packets):
        end, samples, size = start, 0, 0
        while end < len(packets):
            samples += samples_per_packet(packets[end])
            size += len(packets[end])
            if end > start and (samples > max_seconds * OGG_RATE or size > max_bytes):
                break
            end += 1
        if end < len(packets):
            per_second = max(1, int(OGG_RATE / max(120, samples_per_packet(packets[start]))))
            window = max(1, per_second // 2)
            first = max(start + (end - start) // 2, end - 60 * per_second)
            if end - window > first:
                at = min(range(first, end - window), key=lambda i: sum(map(len, packets[i:i + window])))
                end = at + window // 2
        pieces.append(packets[start:max(end, start + 1)])
        start += len(pieces[-1])
    return pieces


def duration_seconds(packets: List[bytes]) -> float:
    return sum(samples_per_packet(p) for p in packets) / OGG_RATE


def _page(flags: int, granule: int, serial: int, seq: int, packets: List[bytes]) -> bytes:
    lacing = []
    for p in packets:
        rem = len(p)
        while rem >= 255:
            lacing.append(255)
            rem -= 255
        lacing.append(rem)
    body = b"".join(packets)
    head = struct.pack("<4sBBqIIIB", b"OggS", 0, flags, granule, serial, seq, 0, len(lacing))
    raw = head + bytes(lacing) + body
    crc = _ogg_crc(raw)
    return raw[:22] + struct.pack("<I", crc) + raw[26:]


def to_ogg(packets: List[bytes], serial: int = 0x54424E44) -> bytes:
    """Wrap Opus packets in an Ogg Opus stream (mono)."""
    head = struct.pack("<8sBBHIhB", b"OpusHead", 1, 1, PRE_SKIP, 16000, 0, 0)
    vendor = b"thought-band"
    tags = struct.pack("<8sI", b"OpusTags", len(vendor)) + vendor + struct.pack("<I", 0)
    out = [_page(0x02, 0, serial, 0, [head]), _page(0x00, 0, serial, 1, [tags])]
    seq = 2
    granule = 0
    batch: List[bytes] = []
    batch_lacing = 0
    for i, p in enumerate(packets):
        need = len(p) // 255 + 1
        if batch and batch_lacing + need > 255:
            out.append(_page(0x00, granule, serial, seq, batch))
            seq += 1
            batch, batch_lacing = [], 0
        batch.append(p)
        batch_lacing += need
        granule += samples_per_packet(p)
    if batch:
        out.append(_page(0x04, granule, serial, seq, batch))
    return b"".join(out)


def convert(data: bytes) -> Tuple[bytes, float, int]:
    """Zepp bytes -> (ogg bytes, duration seconds, dropped trailing bytes)."""
    packets, trailing = parse_packets(data)
    return to_ogg(packets), duration_seconds(packets), trailing


def wrap_packets(packets: List[bytes]) -> bytes:
    """Inverse of parse_packets; used by tests and the watch simulator."""
    return b"".join(struct.pack(">II", len(p), 0) + p for p in packets)
