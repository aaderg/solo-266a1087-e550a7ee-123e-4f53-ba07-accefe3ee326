"""A minimal streaming ZIP writer (STORED members) with constant memory.

Members are written to any binary sink.  Local headers use the data-descriptor
flag so CRC/sizes can be appended after each member without seeking; the
central directory is written at close.  This lets the HTTP layer stream a
multi-hundred-MB layer while buffering only one record at a time.
"""

from __future__ import annotations

import struct
import zlib
from typing import Any, Protocol


class ByteSink(Protocol):
    def write(self, data: bytes) -> int: ...


DOS_DATE = ((2026 - 1980) << 9) | (12 << 5) | 12  # 2026-12-12
DOS_TIME = 0
FLAG_UTF8 = 0x0800
FLAG_DATA_DESCRIPTOR = 0x0008


class StreamingZip:
    def __init__(self, sink: ByteSink):
        self.sink = sink
        self.offset = 0
        self.entries: list[dict[str, Any]] = []
        self._cur: dict[str, Any] | None = None

    def _write(self, data: bytes) -> None:
        self.sink.write(data)
        self.offset += len(data)

    def start_member(self, name: str) -> None:
        if self._cur is not None:
            raise RuntimeError("previous member not finished")
        name_b = name.encode("utf-8")
        flags = FLAG_UTF8 | FLAG_DATA_DESCRIPTOR
        header = struct.pack(
            "<IHHHHHIIIHH",
            0x04034B50,      # local file header signature
            20,              # version needed to extract
            flags,
            0,               # compression: stored
            DOS_TIME,
            DOS_DATE,
            0,               # crc (filled in data descriptor)
            0,               # compressed size
            0,               # uncompressed size
            len(name_b),
            0,               # extra length
        )
        self._write(header + name_b)
        self._cur = {
            "name": name_b,
            "crc": 0,
            "size": 0,
            "local_offset": self.offset - len(header) - len(name_b),
        }

    def write(self, data: bytes) -> None:
        if self._cur is None:
            raise RuntimeError("start_member() first")
        if not data:
            return
        self._cur["crc"] = zlib.crc32(data, self._cur["crc"]) & 0xFFFFFFFF
        self._cur["size"] += len(data)
        self._write(data)

    def finish_member(self) -> None:
        cur = self._cur
        if cur is None:
            raise RuntimeError("no open member")
        self._write(struct.pack(
            "<IIII",
            0x08074B50,      # data descriptor signature
            cur["crc"],
            cur["size"],     # compressed size (stored)
            cur["size"],     # uncompressed size
        ))
        self.entries.append(cur)
        self._cur = None

    def finish(self) -> None:
        if self._cur is not None:
            self.finish_member()
        cd_start = self.offset
        for e in self.entries:
            name_b = e["name"]
            self._write(struct.pack(
                "<IHHHHHHIIIHHHHHII",
                0x02014B50,  # central directory signature
                20,          # version made by
                20,          # version needed
                FLAG_UTF8 | FLAG_DATA_DESCRIPTOR,
                0,           # stored
                DOS_TIME,
                DOS_DATE,
                e["crc"],
                e["size"],
                e["size"],
                len(name_b),
                0,  # extra
                0,  # comment
                0,  # disk number start
                0,  # internal attributes
                0,  # external attributes
                e["local_offset"],
            ) + name_b)
        cd_size = self.offset - cd_start
        self._write(struct.pack(
            "<IHHHHIIH",
            0x06054B50,  # end of central directory
            0,           # this disk
            0,           # disk with CD
            len(self.entries),
            len(self.entries),
            cd_size,
            cd_start,
            0,           # comment length
        ))


class ChunkedSink:
    """Wraps a socket file object with HTTP/1.1 chunked transfer framing."""

    def __init__(self, wfile: Any, flush_every: int = 64 * 1024):
        self.wfile = wfile
        self.flush_every = flush_every
        self._buf = bytearray()
        self.closed = False

    def write(self, data: bytes) -> int:
        self._buf.extend(data)
        if len(self._buf) >= self.flush_every:
            self._flush()
        return len(data)

    def _flush(self) -> None:
        if not self._buf:
            return
        chunk = bytes(self._buf)
        self.wfile.write(f"{len(chunk):X}\r\n".encode("ascii"))
        self.wfile.write(chunk)
        self.wfile.write(b"\r\n")
        self.wfile.flush()
        self._buf.clear()

    def finish(self) -> None:
        if self.closed:
            return
        self._flush()
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()
        self.closed = True
