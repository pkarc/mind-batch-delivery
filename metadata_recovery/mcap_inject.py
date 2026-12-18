"""
Add MCAP Metadata records to an existing .mcap WITHOUT decoding it. Standard library only.

Chunks (compressed or not) are copied byte for byte. The new Metadata records go right
after the Header record; every absolute offset that points past that spot (ChunkIndex,
AttachmentIndex, MetadataIndex, SummaryOffset, Footer) is shifted, the new records get
MetadataIndex entries, Statistics.metadata_count is bumped, and the CRCs are recomputed
when the original carried them (0 stays 0).

Spec: https://mcap.dev/spec  (record layout, opcodes, summary section)
"""

import struct
import zlib
from pathlib import Path

MAGIC = b"\x89MCAP0\r\n"
OP_HEADER, OP_FOOTER, OP_CHUNK, OP_MESSAGE_INDEX = 0x01, 0x02, 0x06, 0x07
OP_CHUNK_INDEX, OP_ATTACHMENT, OP_ATTACHMENT_INDEX = 0x08, 0x09, 0x0A
OP_STATISTICS, OP_METADATA, OP_METADATA_INDEX = 0x0B, 0x0C, 0x0D
OP_SUMMARY_OFFSET, OP_DATA_END = 0x0E, 0x0F
FOOTER_RECORD_SIZE = 1 + 8 + 20
COPY_BLOCK = 8 * 1024 * 1024


class McapError(Exception):
    pass


def _string(s: str) -> bytes:
    b = s.encode("utf-8")
    return struct.pack("<I", len(b)) + b


def _read_string(buf: bytes, pos: int):
    (n,) = struct.unpack_from("<I", buf, pos)
    return buf[pos + 4:pos + 4 + n].decode("utf-8"), pos + 4 + n


def _record(opcode: int, content: bytes) -> bytes:
    return struct.pack("<BQ", opcode, len(content)) + content


def metadata_record(name: str, fields: dict) -> bytes:
    """A Metadata record. Values must be strings (the MCAP map is string -> string)."""
    body = b"".join(_string(k) + _string(v) for k, v in fields.items())
    return _record(OP_METADATA, _string(name) + struct.pack("<I", len(body)) + body)


def _parse_metadata(content: bytes):
    name, pos = _read_string(content, 0)
    (mlen,) = struct.unpack_from("<I", content, pos)
    pos += 4
    end, fields = pos + mlen, {}
    while pos < end:
        k, pos = _read_string(content, pos)
        v, pos = _read_string(content, pos)
        fields[k] = v
    return name, fields


def _read_record_head(f, pos: int):
    f.seek(pos)
    head = f.read(9)
    if len(head) < 9:
        raise McapError(f"truncated record header at {pos}")
    opcode, length = struct.unpack("<BQ", head)
    return opcode, length


def _layout(f, size: int) -> dict:
    """Locate the Header, DataEnd, summary section and Footer; list Metadata names in the data section."""
    f.seek(0)
    if f.read(8) != MAGIC:
        raise McapError("not an MCAP file (bad leading magic)")
    f.seek(size - 8)
    if f.read(8) != MAGIC:
        raise McapError("bad trailing magic (truncated file?)")
    footer_pos = size - 8 - FOOTER_RECORD_SIZE
    opcode, length = _read_record_head(f, footer_pos)
    if opcode != OP_FOOTER or length != 20:
        raise McapError("missing footer record")
    summary_start, summary_offset_start, summary_crc = struct.unpack("<QQI", f.read(20))

    opcode, length = _read_record_head(f, 8)
    if opcode != OP_HEADER:
        raise McapError("first record is not a Header")
    header_end = 8 + 9 + length

    names, pos = [], header_end
    while True:
        opcode, length = _read_record_head(f, pos)
        if opcode == OP_DATA_END:
            data_end = pos
            break
        if opcode == OP_METADATA:
            names.append(_parse_metadata(f.read(length))[0])
        pos += 9 + length
        if pos >= size:
            raise McapError("DataEnd not found")
    f.seek(data_end + 9)
    (data_crc,) = struct.unpack("<I", f.read(4))
    return dict(footer_pos=footer_pos, summary_start=summary_start, summary_offset_start=summary_offset_start,
                summary_crc=summary_crc, header_end=header_end, data_end=data_end, data_crc=data_crc,
                metadata_names=names)


def head_metadata_names(head: bytes) -> set:
    """
    Metadata record names visible at the start of a file, from its first bytes only. Walks the
    records right after the Header and stops at the first one that is not Metadata (or when the
    bytes run out). This is where convert.py writes them; a file that keeps them elsewhere is
    still caught by the full check in inject_metadata.
    """
    if head[:8] != MAGIC or len(head) < 17 or head[8] != OP_HEADER:
        return set()
    (hlen,) = struct.unpack_from("<Q", head, 9)
    pos, names = 8 + 9 + hlen, set()
    while pos + 9 <= len(head):
        opcode, length = struct.unpack_from("<BQ", head, pos)
        if opcode != OP_METADATA or pos + 9 + length > len(head):
            break
        names.add(_parse_metadata(head[pos + 9:pos + 9 + length])[0])
        pos += 9 + length
    return names


def _copy(f_in, f_out, start: int, end: int, crc: int = None):
    f_in.seek(start)
    left = end - start
    while left > 0:
        block = f_in.read(min(COPY_BLOCK, left))
        if not block:
            raise McapError("unexpected end of file while copying")
        f_out.write(block)
        if crc is not None:
            crc = zlib.crc32(block, crc)
        left -= len(block)
    return crc


def _shift_summary_record(opcode: int, content: bytes, delta: int) -> bytes:
    if opcode == OP_CHUNK_INDEX:
        b = bytearray(content)
        (chunk_start,) = struct.unpack_from("<Q", b, 16)
        struct.pack_into("<Q", b, 16, chunk_start + delta)
        (mio_len,) = struct.unpack_from("<I", b, 32)
        for p in range(36, 36 + mio_len, 10):
            (off,) = struct.unpack_from("<Q", b, p + 2)
            struct.pack_into("<Q", b, p + 2, off + delta)
        return bytes(b)
    if opcode in (OP_ATTACHMENT_INDEX, OP_METADATA_INDEX):
        b = bytearray(content)
        (off,) = struct.unpack_from("<Q", b, 0)
        struct.pack_into("<Q", b, 0, off + delta)
        return bytes(b)
    return content


def inject_metadata(src: Path, dst: Path, records: list) -> dict:
    """
    Write `dst` = `src` + Metadata records. `records` is [(name, {str: str}), ...].
    Only the records `src` does not already have are added, so a file is never changed twice:
    if it has all of them, McapError("already has ...") is raised and `dst` is not written.
    Returns {"added": n, "delta_bytes": n}.
    """
    src, dst = Path(src), Path(dst)
    with open(src, "rb") as f_probe:
        have = set(_layout(f_probe, src.stat().st_size)["metadata_names"])
    records = [(n, f) for n, f in records if n not in have]
    if not records:
        raise McapError("already has all the Metadata records")
    new = [(name, metadata_record(name, fields)) for name, fields in records]
    delta = sum(len(r) for _, r in new)
    with open(src, "rb") as f_in:
        size = src.stat().st_size
        lay = _layout(f_in, size)
        has_summary = lay["summary_start"] != 0
        has_offsets = lay["summary_offset_start"] != 0

        with open(dst, "wb") as f_out:
            crc = zlib.crc32(MAGIC)
            f_out.write(MAGIC)
            crc = _copy(f_in, f_out, 8, lay["header_end"], crc)
            meta_pos, meta_index = lay["header_end"], []
            for name, rec in new:
                f_out.write(rec)
                crc = zlib.crc32(rec, crc)
                meta_index.append((name, meta_pos, len(rec)))
                meta_pos += len(rec)
            crc = _copy(f_in, f_out, lay["header_end"], lay["data_end"], crc)

            data_end_rec = _record(OP_DATA_END, struct.pack("<I", crc if lay["data_crc"] else 0))
            f_out.write(data_end_rec)
            summary_start_new = f_out.tell()

            if not has_summary:
                _copy(f_in, f_out, lay["data_end"] + 9 + 4, lay["footer_pos"])
                footer_summary_start = footer_offsets_start = 0
                summary_crc_value = 0
            else:
                end_records = lay["summary_offset_start"] if has_offsets else lay["footer_pos"]
                f_in.seek(lay["summary_start"])
                raw = f_in.read(end_records - lay["summary_start"])
                recs, pos = [], 0
                while pos < len(raw):
                    opcode, length = struct.unpack_from("<BQ", raw, pos)
                    content = raw[pos + 9:pos + 9 + length]
                    recs.append([opcode, _shift_summary_record(opcode, content, delta)])
                    pos += 9 + length

                for r in recs:
                    if r[0] == OP_STATISTICS:
                        b = bytearray(r[1])
                        (cnt,) = struct.unpack_from("<I", b, 18)
                        struct.pack_into("<I", b, 18, cnt + len(new))
                        r[1] = bytes(b)

                idx = [[OP_METADATA_INDEX, struct.pack("<QQ", off, ln) + _string(name)]
                       for name, off, ln in meta_index]
                at = None
                for i, r in enumerate(recs):
                    if r[0] == OP_METADATA_INDEX:
                        at = i + 1
                if at is None:
                    at = next((i for i, r in enumerate(recs) if r[0] == OP_STATISTICS), len(recs))
                recs[at:at] = idx

                summary = b"".join(_record(op, c) for op, c in recs)
                f_out.write(summary)
                summary_crc_acc = zlib.crc32(summary)

                footer_summary_start = summary_start_new
                if has_offsets:
                    groups, p = [], summary_start_new
                    for op, c in recs:
                        n = 9 + len(c)
                        if groups and groups[-1][0] == op:
                            groups[-1][2] += n
                        else:
                            groups.append([op, p, n])
                        p += n
                    offsets = b"".join(_record(OP_SUMMARY_OFFSET, struct.pack("<BQQ", *g)) for g in groups)
                    footer_offsets_start = f_out.tell()
                    f_out.write(offsets)
                    summary_crc_acc = zlib.crc32(offsets, summary_crc_acc)
                else:
                    footer_offsets_start = 0
                footer_head = struct.pack("<BQQQ", OP_FOOTER, 20, footer_summary_start, footer_offsets_start)
                summary_crc_value = zlib.crc32(footer_head, summary_crc_acc) if lay["summary_crc"] else 0

            footer = _record(OP_FOOTER, struct.pack("<QQI", footer_summary_start, footer_offsets_start,
                                                    summary_crc_value))
            f_out.write(footer)
            f_out.write(MAGIC)
    return {"added": len(new), "delta_bytes": delta}


def verify(path: Path, expected: list = None) -> dict:
    """Structural self-check, standard library only. Raises McapError on any inconsistency."""
    path = Path(path)
    size = path.stat().st_size
    with open(path, "rb") as f:
        lay = _layout(f, size)
        # data CRC
        if lay["data_crc"]:
            crc, left = 0, lay["data_end"]
            f.seek(0)
            while left:
                block = f.read(min(COPY_BLOCK, left))
                crc, left = zlib.crc32(block, crc), left - len(block)
            if crc != lay["data_crc"]:
                raise McapError("data section CRC mismatch")
        found = {}
        pos = lay["header_end"]
        while pos < lay["data_end"]:
            opcode, length = _read_record_head(f, pos)
            if opcode == OP_METADATA:
                name, fields = _parse_metadata(f.read(length))
                found[name] = fields
            pos += 9 + length
        if pos != lay["data_end"]:
            raise McapError("data section records do not tile up to DataEnd")

        n_chunks = 0
        if lay["summary_start"]:
            end = lay["summary_offset_start"] or lay["footer_pos"]
            f.seek(lay["summary_start"])
            raw = f.read(end - lay["summary_start"])
            pos = 0
            while pos < len(raw):
                opcode, length = struct.unpack_from("<BQ", raw, pos)
                c = raw[pos + 9:pos + 9 + length]
                if opcode == OP_CHUNK_INDEX:
                    start, clen = struct.unpack_from("<QQ", c, 16)
                    op, ln = _read_record_head(f, start)
                    if op != OP_CHUNK or ln + 9 != clen:
                        raise McapError(f"ChunkIndex does not point at a chunk (offset {start})")
                    (mio_len,) = struct.unpack_from("<I", c, 32)
                    for p in range(36, 36 + mio_len, 10):
                        (off,) = struct.unpack_from("<Q", c, p + 2)
                        op, _ = _read_record_head(f, off)
                        if op != OP_MESSAGE_INDEX:
                            raise McapError(f"message index offset {off} is not a MessageIndex")
                    n_chunks += 1
                elif opcode == OP_METADATA_INDEX:
                    off, ln = struct.unpack_from("<QQ", c, 0)
                    name, _ = _read_string(c, 16)
                    op, mlen = _read_record_head(f, off)
                    if op != OP_METADATA or mlen + 9 != ln:
                        raise McapError(f"MetadataIndex {name!r} does not point at its Metadata record")
                elif opcode == OP_STATISTICS:
                    (cnt,) = struct.unpack_from("<I", c, 18)
                    if cnt != len(lay["metadata_names"]):
                        raise McapError(f"Statistics.metadata_count={cnt}, found {len(lay['metadata_names'])}")
                elif opcode == OP_ATTACHMENT_INDEX:
                    off, _ = struct.unpack_from("<QQ", c, 0)
                    op, _ = _read_record_head(f, off)
                    if op != OP_ATTACHMENT:
                        raise McapError("AttachmentIndex does not point at an Attachment")
                pos += 9 + length
            if lay["summary_crc"]:
                f.seek(lay["summary_start"])
                acc = zlib.crc32(f.read(lay["footer_pos"] - lay["summary_start"]))
                head = struct.pack("<BQQQ", OP_FOOTER, 20, lay["summary_start"], lay["summary_offset_start"])
                if zlib.crc32(head, acc) != lay["summary_crc"]:
                    raise McapError("summary CRC mismatch")
    for name, fields in (expected or []):
        if found.get(name) != fields:
            raise McapError(f"Metadata {name!r} missing or different after write")
    return {"metadata": sorted(found), "chunks": n_chunks}
