"""Streaming multipart/form-data parser plus safe zip/trio collection.

Uploaded parts are spooled to disk (never fully buffered in memory).  Zip
extraction is hardened against path traversal / zip-slip.
"""

from __future__ import annotations

import os
import re
import shutil
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

try:  # dual invocation: package module or standalone script
    from .errors import ApiError
except ImportError:  # pragma: no cover
    from errors import ApiError

MAX_PART_BYTES = 4 * 1024 * 1024 * 1024  # 4 GiB per part
MAX_TOTAL_BYTES = 8 * 1024 * 1024 * 1024


class PushbackReader:
    """Chunk-oriented reader with a one-byte-ish pushback buffer.

    Reads use ``read1`` when available so a call returns whatever bytes are
    already buffered/available instead of blocking until the requested size is
    filled (important for socket bodies smaller than the read chunk).
    """

    def __init__(self, fp: BinaryIO):
        self.fp = fp
        self.pushbuf = b""

    def read(self, n: int = 65536) -> bytes:
        if n is None or n < 0:
            data = self.pushbuf + self.fp.read()
            self.pushbuf = b""
            return data
        if self.pushbuf:
            d = self.pushbuf[:n]
            self.pushbuf = self.pushbuf[len(d):]
            return d
        read1 = getattr(self.fp, "read1", None)
        if callable(read1):
            return read1(n)
        return self.fp.read(n)

    def readline(self, limit: int = -1) -> bytes:
        if self.pushbuf:
            idx = self.pushbuf.find(b"\n")
            if idx >= 0:
                line = self.pushbuf[: idx + 1]
                self.pushbuf = self.pushbuf[idx + 1 :]
                return line
            head = self.pushbuf
            self.pushbuf = b""
            return head + self.fp.readline(limit)
        return self.fp.readline(limit)

    def unread(self, data: bytes) -> None:
        if data:
            self.pushbuf = data + self.pushbuf


@dataclass
class Part:
    name: str | None
    filename: str | None
    content_type: str | None
    path: Path
    size: int


_DISPOSITION_RE = re.compile(r'(\w+)\s*=\s*"([^"]*)"')


def parse_content_disposition(value: str) -> tuple[str | None, str | None]:
    if not value:
        return None, None
    params = dict(_DISPOSITION_RE.findall(value))
    disposition = value.split(";", 1)[0].strip().lower()
    name = params.get("name")
    filename = params.get("filename")
    if filename is not None:
        # Strip any client-supplied path components (Windows or POSIX).
        filename = filename.replace("\\", "/").split("/")[-1]
        filename = "".join(ch for ch in filename if ord(ch) >= 32 and ch != "\x7f")
        if not filename:
            filename = None
    return (name or None), filename


def _safe_part_filename(part: Part, idx: int) -> str:
    if part.filename:
        return f"part-{idx:02d}-{part.filename}"
    suffix = ".bin"
    if part.content_type and "zip" in part.content_type:
        suffix = ".zip"
    return f"part-{idx:02d}{suffix}"


def parse_multipart(
    rfile: BinaryIO,
    content_type: str,
    dest_dir: Path,
    max_part_bytes: int = MAX_PART_BYTES,
    max_total_bytes: int = MAX_TOTAL_BYTES,
) -> list[Part]:
    match = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', content_type)
    if not match:
        raise ApiError(400, "BAD_CONTENT_TYPE", "multipart 请求缺少 boundary")
    boundary = (match.group(1) or match.group(2)).strip().encode("ascii")
    delim_line = b"--" + boundary
    needle = b"\r\n" + delim_line

    pb = PushbackReader(rfile)
    line = pb.readline()
    while line and not line.startswith(delim_line):
        line = pb.readline()
    if not line:
        raise ApiError(400, "MULTIPART_PARSE", "无法定位 multipart 起始边界")

    parts: list[Part] = []
    total = 0
    dest_dir.mkdir(parents=True, exist_ok=True)

    while True:
        headers: dict[str, str] = {}
        while True:
            hl = pb.readline()
            if not hl:
                raise ApiError(400, "MULTIPART_PARSE", "multipart 头部意外结束")
            if hl in (b"\r\n", b"\n"):
                break
            if b":" in hl:
                k, v = hl.split(b":", 1)
                headers[k.strip().lower().decode("ascii", "replace")] = v.strip().decode(
                    "utf-8", "replace"
                )
        cd = headers.get("content-disposition", "")
        name, filename = parse_content_disposition(cd)
        ctype = headers.get("content-type")

        idx = len(parts)
        part_path = dest_dir / f"part-{idx:02d}.tmp"
        size = _copy_body(pb, needle, part_path, max_part_bytes)
        total += size
        if total > max_total_bytes:
            raise ApiError(413, "UPLOAD_TOO_LARGE", "上传总大小超过服务端限制")
        final_path = dest_dir / _safe_part_filename(
            Part(name, filename, ctype, part_path, size), idx
        )
        if final_path != part_path:
            os.replace(part_path, final_path)
        parts.append(Part(name, filename, ctype, final_path, size))

        suffix = pb.read(2)
        if suffix == b"--":
            pb.readline()
            break
        if suffix != b"\r\n":
            raise ApiError(400, "MULTIPART_PARSE", "multipart 边界后缀非法（请求可能被截断）")

    return parts


def _copy_body(pb: PushbackReader, needle: bytes, out_path: Path, max_bytes: int) -> int:
    keep = len(needle) - 1
    carry = b""
    written = 0
    with open(out_path, "wb") as out:
        while True:
            chunk = pb.read(1 << 16)
            if not chunk:
                raise ApiError(400, "MULTIPART_PARSE", "multipart 正文意外结束（上传截断）")
            data = carry + chunk
            idx = data.find(needle)
            if idx >= 0:
                prefix = data[:idx]
                if prefix:
                    out.write(prefix)
                    written += len(prefix)
                if written > max_bytes:
                    raise ApiError(413, "UPLOAD_TOO_LARGE", "单个上传部分超过大小限制")
                pb.unread(data[idx + len(needle) :])
                out.flush()
                return written
            if len(data) > keep:
                head = data[:-keep]
                out.write(head)
                written += len(head)
                carry = data[-keep:]
            else:
                carry = data
            if written > max_bytes:
                raise ApiError(413, "UPLOAD_TOO_LARGE", "单个上传部分超过大小限制")


def stream_raw_to_file(
    rfile: BinaryIO, out_path: Path, max_bytes: int, length: int | None = None
) -> int:
    written = 0
    remaining = length
    with open(out_path, "wb") as out:
        while True:
            if remaining is not None:
                if remaining <= 0:
                    break
                chunk = rfile.read(min(1 << 16, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
            else:
                read1 = getattr(rfile, "read1", None)
                chunk = read1(1 << 16) if callable(read1) else rfile.read(1 << 16)
                if not chunk:
                    break
            written += len(chunk)
            if written > max_bytes:
                raise ApiError(413, "UPLOAD_TOO_LARGE", "上传文件超过大小限制")
            out.write(chunk)
    return written


def extract_zip_safely(zip_path: Path, dest_dir: Path, max_total: int = 8 * 1024**3) -> Path:
    """Extract a zip into a fresh directory with zip-slip protection."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    root = dest_dir.resolve()
    total = 0
    try:
        with zipfile.ZipFile(zip_path) as zf:
            for info in zf.infolist():
                name = info.filename
                if name.endswith("/"):
                    continue
                # Normalise and reject traversal / absolute / drive paths.
                norm = name.replace("\\", "/")
                if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm) or "\x00" in norm:
                    raise ApiError(400, "ZIP_UNSAFE_PATH", f"压缩包内路径非法: {name}")
                target = (root / norm).resolve()
                if root not in target.parents and target != root:
                    raise ApiError(400, "ZIP_UNSAFE_PATH", f"压缩包路径越界: {name}")
                total += info.file_size
                if total > max_total:
                    raise ApiError(413, "ZIP_TOO_LARGE", "解压后总大小超过限制")
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst, length=1 << 16)
    except zipfile.BadZipFile as exc:
        raise ApiError(400, "BAD_ZIP", f"不是有效的 zip 文件: {exc}") from exc
    return root


def collect_trio(
    staging_dir: Path, parts: list[Part] | None = None
) -> tuple[dict[str, Path], dict[str, str]]:
    """Locate exactly one .shp/.shx/.dbf in staged parts and extracted zips."""
    staging_dir = Path(staging_dir)
    paths: dict[str, Path] = {}
    names: dict[str, str] = {}

    # 1) Explicit field names / part filenames from multipart.
    if parts:
        for p in parts:
            if p.name in ("shp", "shx", "dbf"):
                ext = p.name
                paths[ext] = p.path
                names[ext] = p.filename or f"layer.{ext}"
            elif p.filename:
                low = p.filename.lower()
                for ext in ("shp", "shx", "dbf"):
                    if low.endswith(f".{ext}"):
                        if ext in paths:
                            raise ApiError(400, "DUPLICATE_PART",
                                           f"收到多个 .{ext} 文件，三件套每种扩展名只能有一个")
                        paths[ext] = p.path
                        names[ext] = p.filename
                if low.endswith(".zip") or (p.content_type and "zip" in p.content_type):
                    extracted = extract_zip_safely(p.path, staging_dir / f"unzipped-{len(list(staging_dir.iterdir()))}")
                    _scan_dir_for_trio(extracted, paths, names, overwrite=False)

    # 2) Raw zip uploaded directly.
    raw_zip = staging_dir / "upload.zip"
    if raw_zip.exists():
        extracted = extract_zip_safely(raw_zip, staging_dir / "unzipped")
        _scan_dir_for_trio(extracted, paths, names, overwrite=False)

    # 3) Recursive scan of the whole staging area (covers loose files / zips).
    _scan_dir_for_trio(staging_dir, paths, names, overwrite=True)

    missing = [e for e in ("shp", "shx", "dbf") if e not in paths]
    if missing:
        raise ApiError(
            400,
            "IMPORT_INCOMPLETE",
            "未在上传内容中找到完整三件套，缺少：" + "、".join(f".{e}" for e in missing),
            [{"file": f"*.{e}", "reason": "缺少该文件"} for e in missing],
        )
    return paths, names


def _scan_dir_for_trio(
    root: Path, paths: dict[str, Path], names: dict[str, str], overwrite: bool
) -> None:
    for f in sorted(root.rglob("*")):
        if not f.is_file():
            continue
        low = f.name.lower()
        for ext in ("shp", "shx", "dbf"):
            if low.endswith(f".{ext}"):
                if ext in paths and paths[ext].resolve() != f.resolve():
                    if overwrite:
                        continue
                    raise ApiError(400, "DUPLICATE_PART",
                                   f"找到多个 .{ext} 文件：{paths[ext].name} 与 {f.name}")
                if ext not in paths or overwrite:
                    paths[ext] = f
                    names.setdefault(ext, f.name)
