"""Read the Metadata records of a MinIO .mcap by reading only its tail (mc cat --tail). Read-only."""
import struct, subprocess, json

OP_FOOTER, OP_METADATA, OP_METADATA_INDEX = 0x02, 0x0C, 0x0D
MAGIC_LEN, FOOTER_REC = 8, 1 + 8 + 20


def _tail(path: str, n: int) -> bytes:
    return subprocess.run(["mc", "cat", "--tail", str(n), path], check=True, capture_output=True).stdout


def _s(b, p):
    (n,) = struct.unpack_from("<I", b, p)
    return b[p + 4:p + 4 + n].decode(), p + 4 + n


def read_metadata_from_tail(path: str, size: int, window: int = 1 << 16, max_window: int = 1 << 26, tail_fn=None, names_only: bool = False):
    """Returns {name: {k: v}} using Footer -> MetadataIndex -> Metadata records. Grows the window as needed.
    `tail_fn(path, n)` returns the last n bytes (default: mc cat --tail)."""
    tail_fn = tail_fn or _tail
    while True:
        tail = tail_fn(path, min(window, size))
        base = size - len(tail)
        foot = len(tail) - MAGIC_LEN - FOOTER_REC
        if foot < 0 or tail[foot] != OP_FOOTER or tail[-MAGIC_LEN:][1:5] != b"MCAP":
            raise ValueError("footer not found in tail (not an mcap or truncated)")
        summary_start, _off, _crc = struct.unpack_from("<QQI", tail, foot + 9)
        if summary_start == 0:
            raise ValueError("file has no summary section")
        entries, pos = [], summary_start - base
        if pos < 0:
            need = size - summary_start
        else:
            while pos < foot:
                op, ln = struct.unpack_from("<BQ", tail, pos)
                if op == OP_METADATA_INDEX:
                    off, mlen = struct.unpack_from("<QQ", tail, pos + 9)
                    entries.append((_s(tail, pos + 9 + 16)[0], off, mlen))
                pos += 9 + ln
            if names_only:
                return {name: {} for name, _, _ in entries}
            need = max((size - off for _, off, _ in entries), default=0)
            if need <= len(tail):
                out = {}
                for name, off, mlen in entries:
                    rec = tail[off - base:off - base + mlen]
                    op, ln = struct.unpack_from("<BQ", rec, 0)
                    assert op == OP_METADATA, "MetadataIndex does not point at Metadata"
                    n, p = _s(rec, 9)
                    (maplen,) = struct.unpack_from("<I", rec, p); p += 4
                    end, d = p + maplen, {}
                    while p < end:
                        k, p = _s(rec, p); v, p = _s(rec, p); d[k] = v
                    out[n] = d
                return out
        window = max(need + 4096, window * 2)
        if window > max_window:
            raise ValueError("tail window too large")
