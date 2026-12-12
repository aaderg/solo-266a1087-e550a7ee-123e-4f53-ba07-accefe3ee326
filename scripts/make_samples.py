#!/usr/bin/env python3
"""Generate the bundled good layer and the bad-sample corpus.

Usage:
    python3 scripts/make_samples.py            # write samples/
    python3 scripts/make_samples.py --large 4000 /tmp/large

The generated bad cases each isolate one class of corruption described in the
task (length / record number / SHX offset / count / bbox / truncation /
unclosed ring / duplicate key / field type / mixed new-old files).  Every bad
directory contains a complete ``parcels.shp/.shx/.dbf`` trio.
"""

from __future__ import annotations

import json
import random
import struct
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))

import shapefile as sf  # noqa: E402

SAMPLES = ROOT / "samples"
GOOD_DIR = SAMPLES / "good"
BAD_ROOT = SAMPLES / "bad"

FIELDS = [
    sf.Field("地块编码", "C", 12, 0),
    sf.Field("地块名称", "C", 40, 0),
    sf.Field("地类代码", "C", 10, 0),
    sf.Field("面积", "N", 12, 2),
]

# A small projected-style coordinate frame (metres).
X0, Y0 = 500000.0, 3400000.0


def rect(x, y, w, h):
    return [(x, y), (x + w, y), (x + w, y + h), (x, y + h), (x, y)]


def good_parcels():
    """Return (rings_per_parcel, attr_rows) for the canonical good layer."""
    rings = [
        [rect(X0, Y0, 80.0, 60.0)],
        [rect(X0 + 100, Y0, 90.0, 70.0),
         rect(X0 + 120, Y0 + 18, 30.0, 24.0)],  # parcel 2 has a hole
        [rect(X0, Y0 + 90, 70.0, 55.0)],
        [rect(X0 + 90, Y0 + 100, 85.0, 60.0)],
        [rect(X0 + 190, Y0 + 90, 60.0, 80.0)],
        [rect(X0, Y0 + 165, 120.0, 50.0)],
    ]
    rows = [
        {"地块编码": "DK20260001", "地块名称": "东风村一组01号水田地", "地类代码": "0101", "面积": "4800.00"},
        {"地块编码": "DK20260002", "地块名称": "东风村一组02号园地", "地类代码": "0201", "面积": "6300.00"},
        {"地块编码": "DK20260003", "地块名称": "东风村二组03号旱地", "地类代码": "0102", "面积": "3850.00"},
        {"地块编码": "DK20260004", "地块名称": "东风村二组04号林地", "地类代码": "0301", "面积": "5100.00"},
        {"地块编码": "DK20260005", "地块名称": "东风村三组05号宅基地", "地类代码": "0701", "面积": "4800.00"},
        {"地块编码": "DK20260006", "地块名称": "东风村三组06号坑塘", "地类代码": "0400", "面积": "6000.00"},
    ]
    return rings, rows


def build_trio(rings, rows, fields=None, encoding="gb18030"):
    fields = fields or FIELDS
    shp = sf.write_shp(rings)
    shx = sf.write_shx(shp)
    dbf = sf.write_dbf(fields, rows, encoding)
    return shp, shx, dbf


def write_dir(d: Path, shp: bytes, shx: bytes, dbf: bytes, stem: str = "parcels"):
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{stem}.shp").write_bytes(shp)
    (d / f"{stem}.shx").write_bytes(shx)
    (d / f"{stem}.dbf").write_bytes(dbf)


def patch_u32(buf: bytearray, offset: int, value: int, endian: str = ">"):
    struct.pack_into(endian + "I", buf, offset, value)


def build_large(n: int = 4000, points_per_ring: int = 24, seed: int = 20261212):
    """A larger deterministic layer for performance / memory / write-amp checks."""
    rnd = random.Random(seed)
    rings_all = []
    rows = []
    cols = 40
    for i in range(n):
        cx = X0 + (i % cols) * 220.0 + rnd.uniform(0, 20)
        cy = Y0 + (i // cols) * 180.0 + rnd.uniform(0, 20)
        w = rnd.uniform(60, 120)
        h = rnd.uniform(50, 110)
        # Parametric rectangle perimeter with `points_per_ring` vertices.
        pts = []
        per = 2 * (w + h)
        for k in range(points_per_ring - 1):
            d = per * k / (points_per_ring - 1)
            if d < w:
                x, y = cx + d, cy
            elif d < w + h:
                x, y = cx + w, cy + (d - w)
            elif d < 2 * w + h:
                x, y = cx + w - (d - w - h), cy + h
            else:
                x, y = cx, cy + h - (d - 2 * w - h)
            pts.append((round(x, 3), round(y, 3)))
        pts.append(pts[0])
        rings_all.append([pts])
        code = f"DKL{i + 1:06d}"
        rows.append({
            "地块编码": code,
            "地块名称": f"大规模样本地块{i + 1:06d}",
            "地类代码": "0101",
            "面积": f"{rnd.uniform(1000, 9000):.2f}",
        })
    return build_trio(rings_all, rows)


# ---------------------------------------------------------------------------
# Bad-case builders
# ---------------------------------------------------------------------------

def _good_bytes():
    rings, rows = good_parcels()
    return build_trio(rings, rows), rings, rows


def make_bad_cases() -> list[dict]:
    (shp0, shx0, dbf0), rings, rows = _good_bytes()
    manifest = []

    def case(dirname, shp=None, shx=None, dbf=None, expect_ext="shp", contains=()):
        d = BAD_ROOT / dirname
        write_dir(d, shp if shp is not None else shp0,
                  shx if shx is not None else shx0,
                  dbf if dbf is not None else dbf0)
        manifest.append({
            "dir": f"samples/bad/{dirname}",
            "expect_file_ext": expect_ext,
            "reason_contains": list(contains),
        })

    # 1. SHP declared file length wrong.
    b = bytearray(shp0)
    words = struct.unpack_from(">I", b, 24)[0]
    patch_u32(b, 24, words + 2)
    case("01-shp-length-mismatch", shp=bytes(b), contains=["长度"])

    # 2. SHP magic corrupted.
    b = bytearray(shp0)
    struct.pack_into(">i", b, 0, 1234)
    case("02-shp-bad-magic", shp=bytes(b), contains=["魔数"])

    # 3. SHP header shape type != 5.
    b = bytearray(shp0)
    struct.pack_into("<i", b, 32, 1)
    case("03-shp-wrong-type", shp=bytes(b), contains=["类型"])

    # 4. SHP header bbox inconsistent with records.
    b = bytearray(shp0)
    struct.pack_into("<d", b, 36, 999999.0)
    case("04-shp-bad-bbox", shp=bytes(b), contains=["包围盒"])

    # 5. Non-sequential record number.
    b = bytearray(shp0)
    headers = list(sf.iter_shp_headers(shp0))
    target = headers[1]["offset"]
    struct.pack_into(">i", b, target, 9)
    case("05-shp-bad-record-number", shp=bytes(b), contains=["记录号"])

    # 6. Truncated last record, header length field adjusted to the short file.
    cut = 36
    b = bytearray(shp0[: len(shp0) - cut])
    patch_u32(b, 24, len(b) // 2)
    case("06-shp-truncated", shp=bytes(b), contains=["截断"])

    # 7. Unclosed ring (internally consistent lengths, missing closing point).
    bad_rings = [list(r) for r in rings]
    bad_rings[4] = [bad_rings[4][0][:-1]]  # drop the duplicated first point
    bshp = sf.write_shp(bad_rings)
    bshx = sf.write_shx(bshp)
    case("07-ring-unclosed", shp=bshp, shx=bshx, contains=["未闭合"])

    # 8. SHX offset points at the wrong SHP record header.
    b = bytearray(shx0)
    pos = sf.HEADER_SIZE + 8 * 1
    off_words, len_words = struct.unpack_from(">II", b, pos)
    struct.pack_into(">II", b, pos, off_words + 2, len_words)
    case("08-shx-bad-offset", shx=bytes(b), expect_ext="shx", contains=["偏移"])

    # 9. SHX header length wrong.
    b = bytearray(shx0)
    words = struct.unpack_from(">I", b, 24)[0]
    patch_u32(b, 24, words - 1)
    case("09-shx-length-mismatch", shx=bytes(b), expect_ext="shx", contains=["长度"])

    # 10. SHX has one extra index entry (count mismatch).
    b = bytearray(shx0)
    b += shx0[-8:]
    patch_u32(b, 24, len(b) // 2)
    case("10-shx-count-extra", shx=bytes(b), expect_ext="shx", contains=["条数"])

    # 11. DBF record count reduced while one record removed (cross-file count).
    rec_len = 1 + sum(f.length for f in FIELDS)
    hdr_len = 32 + 32 * len(FIELDS) + 1
    b = bytearray(dbf0[: hdr_len + 5 * rec_len] + bytes([sf.DBF_EOF]))
    struct.pack_into("<I", b, 4, 5)
    case("11-dbf-count-mismatch", dbf=bytes(b), expect_ext="dbf", contains=["条数"])

    # 12. Duplicate 地块编码.
    dup_rows = [dict(r) for r in rows]
    dup_rows[5]["地块编码"] = rows[0]["地块编码"]
    bdbf = sf.write_dbf(FIELDS, dup_rows)
    case("12-duplicate-code", dbf=bdbf, expect_ext="dbf", contains=["重复"])

    # 13. Unsupported DBF field type (N -> D).
    b = bytearray(dbf0)
    area_desc = 32 + 3 * 32  # 4th field descriptor (面积)
    b[area_desc + 11] = ord("D")
    case("13-dbf-bad-field-type", dbf=bytes(b), expect_ext="dbf", contains=["类型"])

    # 14. Missing 地块编码 field.
    no_code_fields = [sf.Field("地块名称", "C", 40), sf.Field("面积", "N", 12, 2)]
    no_code_rows = [{"地块名称": r["地块名称"], "面积": r["面积"]} for r in rows]
    bdbf = sf.write_dbf(no_code_fields, no_code_rows)
    case("14-missing-code-field", dbf=bdbf, expect_ext="dbf", contains=["地块编码"])

    # 15. Mixed new/old trio: 6 SHP records vs 4 DBF records.
    mixed_dbf = sf.write_dbf(FIELDS, rows[:4])
    case("15-mixed-new-old", dbf=mixed_dbf, expect_ext="dbf", contains=["条数"])

    # 16. DBF truncated mid-record with stale record count.
    b = bytearray(dbf0[: len(dbf0) - 25])
    case("16-dbf-truncated", dbf=bytes(b), expect_ext="dbf", contains=["截断"])

    return manifest


def main():
    GOOD_DIR.mkdir(parents=True, exist_ok=True)
    rings, rows = good_parcels()
    shp, shx, dbf = build_trio(rings, rows)
    write_dir(GOOD_DIR, shp, shx, dbf)
    with zipfile.ZipFile(SAMPLES / "good.zip", "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("parcels.shp", shp)
        zf.writestr("parcels.shx", shx)
        zf.writestr("parcels.dbf", dbf)

    manifest = make_bad_cases()
    (SAMPLES / "manifest.json").write_text(
        json.dumps({"code_field": sf.CODE_FIELD, "good": "samples/good",
                    "bad_cases": manifest}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"good layer: {GOOD_DIR} ({len(shp)}+{len(shx)}+{len(dbf)} bytes, {len(rows)} parcels)")
    print(f"bad cases : {len(manifest)} under {BAD_ROOT}")
    for m in manifest:
        print("  -", m["dir"])


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "--large":
        n = int(sys.argv[2]) if len(sys.argv) > 2 else 4000
        out = Path(sys.argv[3]) if len(sys.argv) > 3 else SAMPLES / "large"
        s, x, d = build_large(n)
        write_dir(out, s, x, d)
        print(f"large layer {n} parcels -> {out}: shp={len(s)} shx={len(x)} dbf={len(d)}")
    else:
        main()
