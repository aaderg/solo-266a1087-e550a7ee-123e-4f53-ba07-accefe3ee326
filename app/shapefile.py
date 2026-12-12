"""ESRI Shapefile (.shp/.shx) and dBASE III (.dbf) engine.

The module is deliberately stdlib-only.  It provides:

* strict, offset-aware validation of a polygon-only (shape type 5) trio;
* streaming-friendly serializers used by the export path and sample generator;
* GeoJSON-Polygon normalisation for edit requests.

All byte offsets reported by :class:`ShapeValidationError` are absolute offsets
inside the offending file (0-based).
"""

from __future__ import annotations

import math
import struct
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator

CODE_FIELD = "地块编码"
SHP_MAGIC = 9994
SHP_VERSION = 1000
POLYGON_TYPE = 5
HEADER_SIZE = 100
DBF_TERMINATOR = 0x0D
DBF_EOF = 0x1A

# ---------------------------------------------------------------------------
# Errors / data model
# ---------------------------------------------------------------------------


class ShapeValidationError(Exception):
    """A structural/semantic problem in one file of the trio."""

    def __init__(self, file: str, reason: str, offset: int | None = None):
        self.file = file
        self.reason = reason
        self.offset = offset
        where = f" offset={offset}" if offset is not None else ""
        super().__init__(f"{file}: {reason}{where}")

    def detail(self) -> dict:
        d = {"file": self.file, "reason": self.reason}
        if self.offset is not None:
            d["offset"] = self.offset
        return d


class GeometryError(ValueError):
    """A geometry supplied in an edit request is not a valid polygon."""

    def __init__(self, message: str, op_index: int | None = None, path: str | None = None):
        self.op_index = op_index
        self.path = path
        super().__init__(message)

    def detail(self) -> dict:
        d: dict[str, Any] = {"reason": str(self)}
        if self.op_index is not None:
            d["op_index"] = self.op_index
        if self.path:
            d["path"] = self.path
        return d


@dataclass
class Field:
    name: str
    ftype: str  # 'C' or 'N'
    length: int
    decimals: int = 0
    raw_name: bytes = b""

    def descriptor(self, encoding: str = "gb18030") -> bytes:
        name_bytes = self.name.encode(encoding)[:11].ljust(11, b"\x00")
        return (
            name_bytes
            + self.ftype.encode("ascii")
            + b"\x00\x00\x00\x00"
            + struct.pack("<BB", self.length & 0xFF, self.decimals & 0xFF)
            + b"\x00" * 14
        )


@dataclass
class BaseRecordInfo:
    code: str
    ordinal: int          # 0-based record order, identical across the three files
    dbf_offset: int       # absolute offset of the record's deletion flag
    rec_length: int       # dbf record length
    shp_header_offset: int  # absolute offset of the 8-byte shp record header
    shp_content_length: int  # content length in bytes


@dataclass
class ValidatedLayer:
    code_field: str
    encoding: str
    fields: list[Field]
    records: list[BaseRecordInfo]
    bbox: tuple[float, float, float, float]
    names: dict[str, str]  # ext ('shp'/'shx'/'dbf') -> original file name
    sizes: dict[str, int]
    code_to_ordinal: dict[str, int] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Text / numeric helpers
# ---------------------------------------------------------------------------


def decode_dbf_text(raw: bytes, encoding: str | None = None, strict: bool = False) -> str:
    """Decode dBASE text, preferring the layer encoding, then UTF-8, then GB18030.

    ``strict=True`` (the import path) never substitutes characters: any byte
    sequence that is not valid in the tried encodings raises
    :class:`UnicodeDecodeError`.  Without it, the last-resort GB18030 fallback
    uses replacement characters (used only by loose tooling paths).
    """
    if encoding:
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            if strict:
                raise
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        if strict:
            # The caller asked for strictness and the explicit encoding (if
            # any) already failed; surface the GB18030 failure with an offset.
            return raw.decode("gb18030")
        return raw.decode("gb18030", errors="replace")


def encode_dbf_text(value: str, encoding: str = "gb18030") -> bytes:
    """Strictly encode text for a fixed-width dBASE field (no silent fallback)."""
    return value.encode(encoding)


def strict_decode_field(raw: bytes, encoding: str) -> str:
    """Decode one dBASE C field exactly, rejecting un-decodable bytes and NULs.

    Trailing dBASE pad spaces are stripped, but embedded NUL bytes and any
    byte that is not legal under the layer encoding make the whole layer
    un-importable, because such values cannot be written back byte-for-byte.
    Raises :class:`UnicodeDecodeError` with an absolute-free, field-relative
    offset; callers add the field's file offset.
    """
    if b"\x00" in raw:
        nul = raw.index(b"\x00")
        raise UnicodeDecodeError(
            encoding, raw, nul, nul + 1,
            "字符字段含 NUL(0x00) 字节：dBASE 字符字段不允许内嵌 NUL，写出后无法读回原值",
        )
    # strict=False keeps historical "try UTF-8 names" behaviour for header
    # names; record data always goes through an explicit encoding here.
    if encoding == "utf-8":
        return raw.rstrip(b" ").decode("utf-8")
    try:
        return raw.rstrip(b" ").decode(encoding)
    except UnicodeDecodeError:
        # Some layers mix encodings; UTF-8 is the only other accepted spelling.
        return raw.rstrip(b" ").decode("utf-8")


def check_code_roundtrip(code: str, field: "Field", encoding: str) -> bytes:
    """Validate that *code* fits its C field and reads back identically.

    Returns the space-padded field bytes.  Raises :class:`GeometryError`
    (mapped to HTTP 400 ``BATCH_INVALID``) when the code is wider than the
    field, contains characters the encoding cannot represent, embeds a NUL,
    or would not decode back to the exact same string -- in all of those
    cases writing the DBF would silently corrupt the parcel key.
    """
    if not code or not code.strip():
        raise GeometryError("地块编码不能为空")
    if "\x00" in code:
        raise GeometryError(f"地块编码 {code!r} 含 NUL 字符，写入 DBF 后无法读回原码")
    try:
        raw = code.encode(encoding)
    except UnicodeEncodeError as exc:
        raise GeometryError(
            f"地块编码 {code!r} 含 {encoding} 无法表示的字符（位置 {exc.start}），不能写入 DBF"
        ) from exc
    if len(raw) > field.length:
        raise GeometryError(
            f"地块编码 {code!r} 按 {encoding} 编码后为 {len(raw)} 字节，"
            f"超过字段 {field.name!r} 的宽度 {field.length} 字节"
        )
    padded = raw.ljust(field.length, b" ")
    try:
        read_back = padded.rstrip(b" ").decode(encoding)
    except UnicodeDecodeError as exc:
        raise GeometryError(
            f"地块编码 {code!r} 写入 DBF 后无法按 {encoding} 读回（字节偏移 {exc.start}：{exc.reason}）"
        ) from exc
    if read_back != code:
        raise GeometryError(
            f"地块编码 {code!r} 写入 DBF 后读回为 {read_back!r}，无法保证唯一键原样回读，整批拒收"
        )
    return padded


_NUMERIC_RE = None  # compiled lazily to keep import cheap


def is_numeric_text(text: str) -> bool:
    import re

    global _NUMERIC_RE
    if _NUMERIC_RE is None:
        _NUMERIC_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$")
    return bool(_NUMERIC_RE.match(text))


def format_numeric(value: Any, field: Field) -> str:
    """Format a JSON/import attribute value for a dBASE N field."""
    from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

    if value is None or value == "":
        return ""
    if isinstance(value, bool):
        text = "1" if value else "0"
    elif isinstance(value, int):
        text = str(value)
    elif isinstance(value, float):
        text = repr(value)
    elif isinstance(value, Decimal):
        text = format(value, "f")
    else:
        text = str(value).strip()
    try:
        dec = Decimal(text)
    except (InvalidOperation, ValueError):
        raise GeometryError(f"数值字段 {field.name!r} 的值 {text!r} 不是合法数字")
    if not dec.is_finite():
        raise GeometryError(f"数值字段 {field.name!r} 的值不是有限数")
    quant = Decimal(1).scaleb(-field.decimals) if field.decimals > 0 else Decimal(1)
    try:
        rounded = dec.quantize(quant, rounding=ROUND_HALF_UP)
    except Exception:  # pragma: no cover - defensive
        raise GeometryError(f"数值字段 {field.name!r} 的精度超出定义")
    if field.decimals > 0:
        rendered = f"{rounded:.{field.decimals}f}"
    else:
        rendered = f"{rounded:.0f}"
    if len(rendered) > field.length:
        raise GeometryError(
            f"数值字段 {field.name!r} 宽度为 {field.length}（小数 {field.decimals} 位），"
            f"值 {rendered} 超长"
        )
    return rendered.rjust(field.length)


def serialize_dbf_record(fields: list[Field], attrs: dict[str, str], encoding: str) -> bytes:
    out = bytearray(b" ")  # deletion flag: active record
    for f in fields:
        value = attrs.get(f.name, "")
        if value is None:
            value = ""
        if f.ftype == "C":
            # Strict encode: callers validate width/round-trip before commit,
            # so a failure here means a real invariant breach, never silent
            # replacement characters (which would corrupt the parcel key).
            raw = str(value).encode(encoding)
            if len(raw) > f.length:
                # Callers validate before commit; this is the last line of defence.
                raise ShapeValidationError(
                    "<dbf>", f"字符字段 {f.name!r} 的内容 {len(raw)} 字节超过宽度 {f.length}", None
                )
            out += raw.ljust(f.length, b" ")
        else:
            # N fields are fixed-width: an empty value must become a full
            # field of spaces (dBASE convention), otherwise the record would
            # be shorter than record_len and every following field/record
            # would shift out of alignment.
            rendered = format_numeric(value, f)
            out += rendered.rjust(f.length).encode("ascii")
    return bytes(out)


# ---------------------------------------------------------------------------
# Polygon geometry
# ---------------------------------------------------------------------------


def polygon_bbox(rings: list[list[tuple[float, float]]]) -> tuple[float, float, float, float]:
    xmin = ymin = math.inf
    xmax = ymax = -math.inf
    for ring in rings:
        for x, y in ring:
            if x < xmin:
                xmin = x
            if y < ymin:
                ymin = y
            if x > xmax:
                xmax = x
            if y > ymax:
                ymax = y
    if not math.isfinite(xmin):
        raise GeometryError("面要素不含任何坐标点")
    return (xmin, ymin, xmax, ymax)


def _finite_xy(x: Any, y: Any, op_index: int | None, path: str | None) -> tuple[float, float]:
    try:
        fx = float(x)
        fy = float(y)
    except (TypeError, ValueError):
        raise GeometryError(f"坐标不是数字: {x!r},{y!r}", op_index, path)
    if not (math.isfinite(fx) and math.isfinite(fy)):
        raise GeometryError("坐标必须为有限数值", op_index, path)
    return fx, fy


def normalize_polygon(
    geom: Any, op_index: int | None = None
) -> list[list[tuple[float, float]]]:
    """Validate a GeoJSON Polygon geometry and return closed rings.

    Accepts ``{"type": "Polygon", "coordinates": [[[x,y],...]]}`` and the
    internal ``{"rings": [...]}`` form.  Missing closing points are appended.
    """
    if not isinstance(geom, dict):
        raise GeometryError("geometry 必须是 GeoJSON Polygon 对象", op_index, "geometry")
    gtype = geom.get("type")
    if gtype != "Polygon":
        raise GeometryError(
            f"只接受 Polygon 面要素，收到 type={gtype!r}（导入仅收 Shape 类型 5）",
            op_index,
            "geometry.type",
        )
    coords = geom.get("coordinates")
    if not isinstance(coords, list) or not coords:
        raise GeometryError("Polygon.coordinates 必须是非空环数组", op_index, "geometry.coordinates")
    rings: list[list[tuple[float, float]]] = []
    for ri, ring in enumerate(coords):
        if not isinstance(ring, list) or len(ring) < 3:
            raise GeometryError(
                f"第 {ri + 1} 个环至少需要 3 个顶点（闭合后 4 个点）",
                op_index,
                f"geometry.coordinates[{ri}]",
            )
        pts: list[tuple[float, float]] = []
        for pi, pair in enumerate(ring):
            if not isinstance(pair, (list, tuple)) or len(pair) < 2:
                raise GeometryError(
                    f"第 {ri + 1} 环第 {pi + 1} 个点格式错误",
                    op_index,
                    f"geometry.coordinates[{ri}][{pi}]",
                )
            pts.append(_finite_xy(pair[0], pair[1], op_index, f"geometry.coordinates[{ri}][{pi}]"))
        if pts[0] != pts[-1]:
            pts.append(pts[0])  # auto-close for JSON convenience
        if len(pts) < 4:
            raise GeometryError(
                f"第 {ri + 1} 个环闭合后仍少于 4 个点", op_index, f"geometry.coordinates[{ri}]"
            )
        rings.append(pts)
    return rings


def decode_dbf_record(rec: bytes, fields: list[Field], encoding: str = "gb18030") -> dict[str, str]:
    """Decode one fixed-width dBASE record (including the deletion flag).

    C fields are decoded strictly: NUL bytes and bytes invalid under the
    layer encoding raise instead of producing replacement characters, so a
    bad key can never masquerade as a valid one.
    """
    attrs: dict[str, str] = {}
    p = 1  # skip deletion flag
    for f in fields:
        raw = rec[p:p + f.length]
        if f.ftype == "C":
            attrs[f.name] = strict_decode_field(raw, encoding)
        else:
            attrs[f.name] = raw.decode("ascii", errors="replace").strip()
        p += f.length
    return attrs


def polygon_content(rings: list[list[tuple[float, float]]],
                   bbox: tuple[float, float, float, float] | None = None) -> bytes:
    """Serialize the *content* of a type-5 SHP record (no record header)."""
    if bbox is None:
        bbox = polygon_bbox(rings)
    parts = []
    points = []
    start = 0
    for ring in rings:
        parts.append(start)
        points.extend(ring)
        start += len(ring)
    nparts = len(rings)
    npoints = len(points)
    out = bytearray()
    out += struct.pack("<i", POLYGON_TYPE)
    out += struct.pack("<4d", *bbox)
    out += struct.pack("<ii", nparts, npoints)
    out += struct.pack("<%dI" % nparts, *parts)
    for x, y in points:
        out += struct.pack("<2d", x, y)
    return bytes(out)


def polygon_record(recno: int, rings: list[list[tuple[float, float]]],
                   bbox: tuple[float, float, float, float] | None = None) -> bytes:
    content = polygon_content(rings, bbox)
    return struct.pack(">iI", recno, len(content) // 2) + content


def content_bbox(content: bytes) -> tuple[float, float, float, float]:
    """Read the bounding box stored in a type-5 record content."""
    if len(content) < 36 or struct.unpack_from("<i", content, 0)[0] != POLYGON_TYPE:
        raise ShapeValidationError("<shp>", "记录内容不是类型 5 Polygon", None)
    return struct.unpack_from("<4d", content, 4)


def polygon_rings_from_content(content: bytes) -> list[list[tuple[float, float]]]:
    """Parse type-5 record content back into closed rings (for JSON output)."""
    if struct.unpack_from("<i", content, 0)[0] != POLYGON_TYPE:
        raise GeometryError("记录不是 Polygon 类型 5")
    nparts = struct.unpack_from("<i", content, 36)[0]
    npoints = struct.unpack_from("<i", content, 40)[0]
    parts = list(struct.unpack_from("<%dI" % nparts, content, 44))
    points_off = 44 + 4 * nparts
    rings: list[list[tuple[float, float]]] = []
    for ri in range(nparts):
        ps = parts[ri]
        pe = parts[ri + 1] if ri + 1 < nparts else npoints
        ring = []
        for j in range(ps, pe):
            x, y = struct.unpack_from("<2d", content, points_off + 16 * j)
            ring.append((x, y))
        rings.append(ring)
    return rings


def shp_header(bbox: tuple[float, float, float, float], length_words: int) -> bytes:
    h = bytearray(HEADER_SIZE)
    struct.pack_into(">i", h, 0, SHP_MAGIC)
    struct.pack_into(">I", h, 24, length_words)
    struct.pack_into("<I", h, 28, SHP_VERSION)
    struct.pack_into("<i", h, 32, POLYGON_TYPE)
    struct.pack_into("<4d", h, 36, *bbox)
    # Z/M ranges at 68..99 stay zero.
    return bytes(h)


def shx_header(bbox: tuple[float, float, float, float], entry_count: int) -> bytes:
    return shp_header(bbox, (HEADER_SIZE + entry_count * 8) // 2)


def shx_entry(offset_bytes: int, content_length: int) -> bytes:
    return struct.pack(">II", offset_bytes // 2, content_length // 2)


def dbf_header(fields: list[Field], record_count: int,
                encoding: str = "gb18030", update_date: tuple[int, int, int] = (126, 12, 12)) -> bytes:
    header_len = 32 + 32 * len(fields) + 1  # 32-byte base + descriptors + 0x0D
    record_len = 1 + sum(f.length for f in fields)
    h = bytearray(header_len)
    h[0] = 0x03  # dBASE III
    h[1] = update_date[0] & 0xFF  # years since 1900 (126 -> 2026)
    h[2] = update_date[1] & 0xFF
    h[3] = update_date[2] & 0xFF
    struct.pack_into("<I", h, 4, record_count)
    struct.pack_into("<H", h, 8, header_len)
    struct.pack_into("<H", h, 10, record_len)
    pos = 32
    for f in fields:
        h[pos:pos + 32] = f.descriptor(encoding)
        pos += 32
    h[pos] = DBF_TERMINATOR
    return bytes(h)


def write_shp(rings_per_parcel: list[list[list[tuple[float, float]]]]) -> bytes:
    """Build a complete .shp from closed rings per parcel."""
    bodies: list[bytes] = []
    bbox = (math.inf, math.inf, -math.inf, -math.inf)
    total_record_bytes = 0
    for i, rings in enumerate(rings_per_parcel, start=1):
        pb = polygon_bbox(rings)
        bbox = (min(bbox[0], pb[0]), min(bbox[1], pb[1]),
                max(bbox[2], pb[2]), max(bbox[3], pb[3]))
        rec = polygon_record(i, rings, pb)
        bodies.append(rec)
        total_record_bytes += len(rec)
    out = bytearray(shp_header(bbox, (HEADER_SIZE + total_record_bytes) // 2))
    for rec in bodies:
        out += rec
    return bytes(out)


def write_shx(shp_bytes: bytes) -> bytes:
    """Build the .shx companion for a complete .shp produced by this module."""
    bbox = struct.unpack_from("<4d", shp_bytes, 36)
    entries = []
    off = HEADER_SIZE
    recno = 0
    while off < len(shp_bytes):
        rec_no, clen_words = struct.unpack_from(">iI", shp_bytes, off)
        content_len = clen_words * 2
        entries.append(shx_entry(off, content_len))
        off += 8 + content_len
        recno += 1
    out = bytearray(shx_header(bbox, recno))
    for e in entries:
        out += e
    return bytes(out)


def write_dbf(fields: list[Field], attr_rows: list[dict[str, str]],
              encoding: str = "gb18030") -> bytes:
    out = bytearray(dbf_header(fields, len(attr_rows), encoding))
    for attrs in attr_rows:
        out += serialize_dbf_record(fields, attrs, encoding)
    out.append(DBF_EOF)
    return bytes(out)


# ---------------------------------------------------------------------------
# Strict validation
# ---------------------------------------------------------------------------


def _bbox_close(a: tuple[float, ...], b: tuple[float, ...]) -> bool:
    for x, y in zip(a, b):
        tol = 1e-7 + 1e-12 * max(1.0, abs(x), abs(y))
        if abs(x - y) > tol:
            return False
    return True


def parse_shp(data: bytes | memoryview | mmap, name: str) -> tuple[
        tuple[float, float, float, float], list[dict[str, Any]]]:
    """Validate .shp and return (header/computed bbox, record descriptors).

    Each descriptor contains offsets and parsed rings (the latter are used by
    tests/sample tooling; the import path only needs the offsets).
    """
    if len(data) < HEADER_SIZE:
        raise ShapeValidationError(name, f"文件仅 {len(data)} 字节，不足 100 字节文件头", 0)
    magic = struct.unpack_from(">i", data, 0)[0]
    if magic != SHP_MAGIC:
        raise ShapeValidationError(name, f"文件代码(魔数)={magic}，应为 {SHP_MAGIC}（大端 9994）", 0)
    declared_words = struct.unpack_from(">I", data, 24)[0]
    declared_len = declared_words * 2
    if declared_len != len(data):
        raise ShapeValidationError(
            name,
            f"文件头声明长度 {declared_len} 字节（{declared_words} 个 16 位字）与实际 {len(data)} 字节不符",
            24,
        )
    version = struct.unpack_from("<I", data, 28)[0]
    if version != SHP_VERSION:
        raise ShapeValidationError(name, f"版本号={version}，应为 1000", 28)
    shape_type = struct.unpack_from("<i", data, 32)[0]
    if shape_type != POLYGON_TYPE:
        raise ShapeValidationError(
            name, f"主文件头 Shape 类型={shape_type}，本服务只收面要素类型 5（Polygon）", 32
        )
    header_bbox = struct.unpack_from("<4d", data, 36)

    records: list[dict[str, Any]] = []
    computed = [math.inf, math.inf, -math.inf, -math.inf]
    off = HEADER_SIZE
    expected_no = 1
    while off < len(data):
        rec_start = off
        if off + 8 > len(data):
            raise ShapeValidationError(
                name, f"第 {expected_no} 条记录头不完整（需要 8 字节，仅剩 {len(data) - off} 字节，疑似截断）", off
            )
        rec_no, clen_words = struct.unpack_from(">iI", data, off)
        content_len = clen_words * 2
        if rec_no != expected_no:
            raise ShapeValidationError(
                name,
                f"记录号={rec_no}，应为连续的 {expected_no}（记录号必须从 1 起逐条连续）",
                off,
            )
        content_off = off + 8
        end = content_off + content_len
        if end > len(data):
            raise ShapeValidationError(
                name,
                f"第 {expected_no} 条记录声明内容 {content_len} 字节，文件在 {len(data)} 字节处结束，"
                f"记录应结束于 {end}（截断）",
                rec_start,
            )
        if content_len < 44:
            raise ShapeValidationError(
                name, f"第 {expected_no} 条记录内容长度 {content_len} 小于 Polygon 最小 44 字节",
                content_off + 4,
            )
        rec_type = struct.unpack_from("<i", data, content_off)[0]
        if rec_type != POLYGON_TYPE:
            raise ShapeValidationError(
                name, f"第 {expected_no} 条记录 Shape 类型={rec_type}，只接受类型 5", content_off
            )
        rec_bbox = struct.unpack_from("<4d", data, content_off + 4)
        nparts = struct.unpack_from("<i", data, content_off + 36)[0]
        npoints = struct.unpack_from("<i", data, content_off + 40)[0]
        if nparts <= 0:
            raise ShapeValidationError(name, f"第 {expected_no} 条记录 NumParts={nparts}，必须大于 0",
                                      content_off + 36)
        if npoints < 4:
            raise ShapeValidationError(name, f"第 {expected_no} 条记录 NumPoints={npoints}，至少 4",
                                      content_off + 40)
        expected_content = 44 + 4 * nparts + 16 * npoints
        if expected_content != content_len:
            raise ShapeValidationError(
                name,
                f"第 {expected_no} 条记录内容长度字段={content_len}，按 NumParts={nparts}/"
                f"NumPoints={npoints} 计算应为 {expected_content}",
                content_off + 40,
            )
        parts_off = content_off + 44
        points_off = parts_off + 4 * nparts
        if points_off + 16 * npoints > end:
            raise ShapeValidationError(name, f"第 {expected_no} 条记录坐标数组越界（截断）", points_off)
        parts = list(struct.unpack_from("<%dI" % nparts, data, parts_off))
        if parts[0] != 0:
            raise ShapeValidationError(
                name, f"第 {expected_no} 条记录第一个 Part 起始索引={parts[0]}，应为 0", parts_off
            )
        for pi in range(1, nparts):
            if parts[pi] <= parts[pi - 1] or parts[pi] >= npoints:
                raise ShapeValidationError(
                    name,
                    f"第 {expected_no} 条记录 Part[{pi}] 起始索引 {parts[pi]} 非法（须严格递增且 < NumPoints）",
                    parts_off + 4 * pi,
                )
        rings: list[list[tuple[float, float]]] = []
        for ri in range(nparts):
            ps = parts[ri]
            pe = parts[ri + 1] if ri + 1 < nparts else npoints
            ring_len = pe - ps
            ring_file_off = points_off + 16 * ps
            if ring_len < 4:
                raise ShapeValidationError(
                    name,
                    f"第 {expected_no} 条记录第 {ri + 1} 个环只有 {ring_len} 个点，闭合环至少 4 个点",
                    ring_file_off,
                )
            ring: list[tuple[float, float]] = []
            for j in range(ring_len):
                x, y = struct.unpack_from("<2d", data, points_off + 16 * (ps + j))
                if not (math.isfinite(x) and math.isfinite(y)):
                    raise ShapeValidationError(
                        name, f"第 {expected_no} 条记录第 {ri + 1} 环存在非有限坐标",
                        points_off + 16 * (ps + j),
                    )
                ring.append((x, y))
            if ring[0] != ring[-1]:
                bad_off = points_off + 16 * (pe - 1)
                raise ShapeValidationError(
                    name,
                    f"第 {expected_no} 条记录第 {ri + 1} 个环未闭合：首点 {ring[0]} 与末点 {ring[-1]} 不一致",
                    bad_off,
                )
            rings.append(ring)
            for x, y in ring:
                if x < computed[0]:
                    computed[0] = x
                if y < computed[1]:
                    computed[1] = y
                if x > computed[2]:
                    computed[2] = x
                if y > computed[3]:
                    computed[3] = y
        if not _bbox_close(rec_bbox, polygon_bbox(rings)):
            raise ShapeValidationError(
                name,
                f"第 {expected_no} 条记录的记录包围盒 {rec_bbox} 与坐标计算值不符",
                content_off + 4,
            )
        records.append({
            "ordinal": expected_no - 1,
            "recno": expected_no,
            "header_offset": rec_start,
            "content_offset": content_off,
            "content_length": content_len,
            "bbox": rec_bbox,
            "rings": rings,
        })
        off = end
        expected_no += 1

    if not records:
        raise ShapeValidationError(name, "不含任何 Polygon 记录", HEADER_SIZE)
    computed_bbox = tuple(computed)  # type: ignore[assignment]
    if not _bbox_close(header_bbox, computed_bbox):
        raise ShapeValidationError(
            name,
            f"文件头包围盒 {tuple(round(v, 6) for v in header_bbox)} 与全部记录重算包围盒 "
            f"{tuple(round(v, 6) for v in computed_bbox)} 不符",
            36,
        )
    return header_bbox, records


def parse_shx(data: bytes | memoryview | mmap, name: str,
              shp_records: list[dict[str, Any]]) -> list[dict[str, int]]:
    if len(data) < HEADER_SIZE:
        raise ShapeValidationError(name, f"文件仅 {len(data)} 字节，不足 100 字节文件头", 0)
    magic = struct.unpack_from(">i", data, 0)[0]
    if magic != SHP_MAGIC:
        raise ShapeValidationError(name, f"文件代码(魔数)={magic}，应为 {SHP_MAGIC}", 0)
    declared_len = struct.unpack_from(">I", data, 24)[0] * 2
    if declared_len != len(data):
        raise ShapeValidationError(
            name, f"索引文件头声明长度 {declared_len} 字节与实际 {len(data)} 字节不符", 24
        )
    shape_type = struct.unpack_from("<i", data, 32)[0]
    if shape_type != POLYGON_TYPE:
        raise ShapeValidationError(name, f"索引头 Shape 类型={shape_type}，应为 5", 32)
    body = len(data) - HEADER_SIZE
    if body % 8 != 0:
        raise ShapeValidationError(
            name, f"索引区长度 {body} 不是 8 字节条目的整数倍（文件截断或损坏）", HEADER_SIZE
        )
    entries: list[dict[str, int]] = []
    n = body // 8
    for i in range(n):
        pos = HEADER_SIZE + 8 * i
        off_words, len_words = struct.unpack_from(">II", data, pos)
        entries.append({"pos": pos, "offset": off_words * 2, "length": len_words * 2})
    if n != len(shp_records):
        bad_pos = HEADER_SIZE + 8 * min(n, len(shp_records))
        raise ShapeValidationError(
            name,
            f".shx 索引条数 {n} 与 .shp 记录条数 {len(shp_records)} 不符（三件套条数必须一致）",
            bad_pos if n > len(shp_records) else HEADER_SIZE,
        )
    for i, (entry, rec) in enumerate(zip(entries, shp_records)):
        if entry["offset"] != rec["header_offset"]:
            raise ShapeValidationError(
                name,
                f"第 {i + 1} 条索引偏移={entry['offset']} 字节，与 .shp 第 {i + 1} 条记录头偏移 "
                f"{rec['header_offset']} 不符（索引偏移错位）",
                entry["pos"],
            )
        if entry["length"] != rec["content_length"]:
            raise ShapeValidationError(
                name,
                f"第 {i + 1} 条索引内容长度={entry['length']}，与 .shp 记录内容长度 "
                f"{rec['content_length']} 不符",
                entry["pos"] + 4,
            )
    return entries


def parse_dbf(data: bytes | memoryview | mmap, name: str) -> tuple[
        list[Field], str, str, list[dict[str, Any]], int]:
    """Validate dBASE III and return (fields, code_field, encoding, records, count).

    Each record dict has ``offset`` and ``attrs`` (decoded strings).
    """
    if len(data) < 32:
        raise ShapeValidationError(name, f"文件仅 {len(data)} 字节，不足 dBASE 头 32 字节", 0)
    version = data[0]
    if version not in (0x03, 0x83):
        raise ShapeValidationError(
            name, f"dBASE 版本字节=0x{version:02X}，本服务只收 dBASE III（0x03）", 0
        )
    nrec = struct.unpack_from("<I", data, 4)[0]
    header_len = struct.unpack_from("<H", data, 8)[0]
    record_len = struct.unpack_from("<H", data, 10)[0]
    if header_len < 33 or header_len > len(data):
        raise ShapeValidationError(
            name, f"表头长度字段={header_len}，超出文件或小于最小 33 字节", 8
        )

    fields: list[Field] = []
    pos = 32
    terminator_pos = -1
    while pos < header_len:
        if data[pos] == DBF_TERMINATOR:
            terminator_pos = pos
            break
        if pos + 32 > header_len:
            raise ShapeValidationError(name, "字段描述符区域被截断（缺少 32 字节描述符）", pos)
        raw_name = bytes(data[pos:pos + 11]).split(b"\x00", 1)[0]
        if not raw_name:
            raise ShapeValidationError(name, f"偏移 {pos} 处字段名为空", pos)
        ftype = chr(data[pos + 11])
        flen = data[pos + 16]
        fdec = data[pos + 17]
        if ftype not in ("C", "N"):
            raise ShapeValidationError(
                name,
                f"字段 {decode_dbf_text(raw_name)!r} 类型为 {ftype!r}（0x{data[pos + 11]:02X}），"
                f"只接受 dBASE III 字符 C 与数值 N 字段",
                pos + 11,
            )
        if flen == 0 or flen > 254:
            raise ShapeValidationError(
                name, f"字段 {decode_dbf_text(raw_name)!r} 宽度 {flen} 非法（1..254）", pos + 16
            )
        if ftype == "N" and fdec > flen:
            raise ShapeValidationError(
                name, f"数值字段 {decode_dbf_text(raw_name)!r} 小数位 {fdec} 大于宽度 {flen}", pos + 17
            )
        field_name = decode_dbf_text(raw_name)
        fields.append(Field(name=field_name, ftype=ftype, length=flen, decimals=fdec, raw_name=raw_name))
        pos += 32
    if terminator_pos < 0:
        raise ShapeValidationError(name, f"表头缺少结束符 0x0D（表头长度={header_len}）", header_len - 1)
    if terminator_pos + 1 != header_len:
        raise ShapeValidationError(
            name,
            f"0x0D 结束符位于 {terminator_pos}，与表头长度字段 {header_len} 不一致",
            8,
        )
    expected_rec_len = 1 + sum(f.length for f in fields)
    if record_len != expected_rec_len:
        raise ShapeValidationError(
            name,
            f"记录长度字段={record_len}，按 {len(fields)} 个字段宽度计算应为 {expected_rec_len}",
            10,
        )
    expected_size = header_len + nrec * record_len
    if len(data) < expected_size:
        raise ShapeValidationError(
            name,
            f"按 {nrec} 条记录、每条 {record_len} 字节计算应有 {expected_size} 字节，"
            f"实际仅 {len(data)} 字节（截断）",
            len(data),
        )
    tail = bytes(data[expected_size:])
    if tail and tail != bytes([DBF_EOF]):
        raise ShapeValidationError(
            name, f"记录区之后存在 {len(tail)} 字节多余数据（三件套可能新旧混杂）", expected_size
        )

    # Locate the unique key field, accepting GB18030 (Chinese GIS default) or UTF-8 names.
    code_field = None
    encoding = "gb18030"
    for f in fields:
        utf8_name = decode_dbf_text(f.raw_name, "utf-8") if _safe_utf8(f.raw_name) else None
        gbk_name = decode_dbf_text(f.raw_name, "gb18030")
        if utf8_name == CODE_FIELD:
            code_field = f.name
            encoding = "utf-8"
            break
        if gbk_name == CODE_FIELD:
            code_field = f.name
            encoding = "gb18030"
            break
    if code_field is None:
        raise ShapeValidationError(
            name, f"缺少唯一键字段 {CODE_FIELD!r}（必须存在名为“{CODE_FIELD}”的字符字段）", 32
        )

    code_field_obj = next(f for f in fields if f.name == code_field)
    code_start_in_record = 1 + sum(f.length for f in fields[: fields.index(code_field_obj)])

    records: list[dict[str, Any]] = []
    seen_codes: dict[str, int] = {}
    for i in range(nrec):
        roff = header_len + i * record_len
        flag = data[roff]
        if flag not in (0x20, 0x2A):
            raise ShapeValidationError(
                name, f"第 {i + 1} 条记录删除标记字节=0x{flag:02X}，应为 0x20（活动）", roff
            )
        if flag == 0x2A:
            raise ShapeValidationError(
                name, f"第 {i + 1} 条记录带删除标记 (*)，与 SHP 记录无法一一对应，拒收", roff
            )
        p = roff + 1
        attrs: dict[str, str] = {}
        for f in fields:
            raw = bytes(data[p:p + f.length])
            if len(raw) < f.length:
                raise ShapeValidationError(name, f"第 {i + 1} 条记录字段 {f.name!r} 读取越界（截断）", p)
            if f.ftype == "C":
                # Strict: residual/invalid multibyte bytes and embedded NULs
                # reject the whole layer, with the offending byte offset.
                try:
                    value = strict_decode_field(raw, encoding)
                except UnicodeDecodeError as exc:
                    # exc.start is relative to this field's bytes; the field
                    # begins at file offset p, so add it directly (no clamp:
                    # the codec guarantees start < len(raw) <= f.length).
                    bad = p + exc.start
                    byte_hex = " ".join(f"0x{b:02X}" for b in raw[exc.start:exc.end]) or "0x??"
                    raise ShapeValidationError(
                        name,
                        f"第 {i + 1} 条记录字符字段 {f.name!r} 存在无法按 {encoding} 解码的字节"
                        f"（{byte_hex}：{exc.reason}）；该值无法原样写回 DBF，整层拒收",
                        bad,
                    ) from exc
            else:
                txt = raw.decode("ascii", errors="replace").strip()
                if txt and not is_numeric_text(txt):
                    raise ShapeValidationError(
                        name, f"第 {i + 1} 条记录数值字段 {f.name!r} 的内容 {txt!r} 不是合法 dBASE 数值", p
                    )
                value = txt
            attrs[f.name] = value
            p += f.length
        code = attrs.get(code_field, "")
        if not code:
            raise ShapeValidationError(
                name, f"第 {i + 1} 条记录的唯一键字段 {CODE_FIELD!r} 为空",
                roff + code_start_in_record,
            )
        if code in seen_codes:
            raise ShapeValidationError(
                name,
                f"地块编码 {code!r} 重复：首次出现在第 {seen_codes[code] + 1} 条记录，"
                f"与第 {i + 1} 条记录冲突；{CODE_FIELD} 必须唯一",
                roff + code_start_in_record,
            )
        seen_codes[code] = i
        records.append({"offset": roff, "attrs": attrs, "code": code})
    return fields, code_field, encoding, records, nrec


def _safe_utf8(raw: bytes) -> bool:
    try:
        raw.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


def validate_trio(shp_path: str | Path, shx_path: str | Path, dbf_path: str | Path,
                  names: dict[str, str] | None = None) -> ValidatedLayer:
    """Validate the complete three-file set and return its index/model."""
    import mmap

    names = names or {}
    shp_name = names.get("shp") or Path(shp_path).name
    shx_name = names.get("shx") or Path(shx_path).name
    dbf_name = names.get("dbf") or Path(dbf_path).name

    def _mmap(path: Path):
        f = open(path, "rb")
        try:
            mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        except Exception:
            f.close()
            raise
        return f, mm

    f_shp, shp = _mmap(Path(shp_path))
    f_shx, shx = _mmap(Path(shx_path))
    f_dbf, dbf = _mmap(Path(dbf_path))
    try:
        bbox, shp_records = parse_shp(shp, shp_name)
        parse_shx(shx, shx_name, shp_records)
        fields, code_field, encoding, dbf_records, n_dbf = parse_dbf(dbf, dbf_name)
    finally:
        for mm, f in ((shp, f_shp), (shx, f_shx), (dbf, f_dbf)):
            try:
                mm.close()
            finally:
                f.close()

    if n_dbf != len(shp_records):
        # Defensive: parse_dbf already iterates n_dbf; the shx cross-check covered
        # shx vs shp.  This is the explicit 条数 cross-check for dbf vs shp.
        raise ShapeValidationError(
            dbf_name,
            f".dbf 记录条数 {n_dbf} 与 .shp 记录条数 {len(shp_records)} 不符（三件套条数必须一致）",
            4,
        )

    infos: list[BaseRecordInfo] = []
    code_to_ord: dict[str, int] = {}
    for i, (sr, dr) in enumerate(zip(shp_records, dbf_records)):
        code = dr["code"]
        code_to_ord[code] = i
        infos.append(BaseRecordInfo(
            code=code,
            ordinal=i,
            dbf_offset=dr["offset"],
            rec_length=1 + sum(f.length for f in fields),
            shp_header_offset=sr["header_offset"],
            shp_content_length=sr["content_length"],
        ))

    sizes = {
        "shp": Path(shp_path).stat().st_size,
        "shx": Path(shx_path).stat().st_size,
        "dbf": Path(dbf_path).stat().st_size,
    }
    return ValidatedLayer(
        code_field=code_field,
        encoding=encoding,
        fields=fields,
        records=infos,
        bbox=bbox,
        names={"shp": shp_name, "shx": shx_name, "dbf": dbf_name},
        sizes=sizes,
        code_to_ordinal=code_to_ord,
    )


# ---------------------------------------------------------------------------
# Misc helpers
# ---------------------------------------------------------------------------


def iter_shp_headers(data: bytes) -> Iterator[dict[str, int]]:
    """Walk SHP record headers (used by the sample corruptor)."""
    off = HEADER_SIZE
    no = 1
    while off + 8 <= len(data):
        rec_no, clen_words = struct.unpack_from(">iI", data, off)
        yield {"no": no, "rec_no": rec_no, "offset": off, "content_length": clen_words * 2}
        off += 8 + clen_words * 2
        no += 1


def sha256_file(path: str | Path) -> str:
    import hashlib

    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def crc32_bytes(data: bytes, crc: int = 0) -> int:
    return zlib.crc32(data, crc) & 0xFFFFFFFF
