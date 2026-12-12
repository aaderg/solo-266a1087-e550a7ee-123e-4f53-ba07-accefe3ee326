"""Unit tests for the Shapefile/dBASE engine and the streaming ZIP writer."""

from __future__ import annotations

import io
import json
import struct
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))

import shapefile as sf  # noqa: E402
from zipstream import StreamingZip  # noqa: E402


class GoodSampleTests(unittest.TestCase):
    def test_good_sample_validates(self):
        d = ROOT / "samples" / "good"
        layer = sf.validate_trio(d / "parcels.shp", d / "parcels.shx", d / "parcels.dbf")
        self.assertEqual(layer.code_field, sf.CODE_FIELD)
        self.assertEqual(layer.encoding, "gb18030")
        self.assertEqual(len(layer.records), 6)
        self.assertAlmostEqual(layer.bbox[2], 500250.0, places=6)
        self.assertAlmostEqual(layer.bbox[3], 3400215.0, places=6)
        self.assertIn("DK20260001", layer.code_to_ordinal)

    def test_all_bad_cases_rejected_with_offset(self):
        manifest = json.loads((ROOT / "samples" / "manifest.json").read_text(encoding="utf-8"))
        for case in manifest["bad_cases"]:
            with self.subTest(case=case["dir"]):
                d = ROOT / case["dir"]
                with self.assertRaises(sf.ShapeValidationError) as cm:
                    sf.validate_trio(d / "parcels.shp", d / "parcels.shx", d / "parcels.dbf")
                err = cm.exception
                self.assertTrue(err.file.endswith(case["expect_file_ext"]),
                                f"file {err.file}")
                self.assertIsInstance(err.offset, int)
                self.assertTrue(any(k in err.reason for k in case["reason_contains"]),
                                f"reason {err.reason!r}")


class RoundTripTests(unittest.TestCase):
    def test_polygon_with_hole_roundtrip(self):
        fields = [sf.Field("地块编码", "C", 12), sf.Field("面积", "N", 12, 2)]
        # One parcel with an outer ring and a hole ring.
        rings = [
            [(0.0, 0.0), (100.0, 0.0), (100.0, 80.0), (0.0, 80.0), (0.0, 0.0)],
            [(10.0, 10.0), (30.0, 10.0), (30.0, 30.0), (10.0, 30.0), (10.0, 10.0)],
        ]
        rows = [{"地块编码": "T1", "面积": "1234.56"}]
        shp = sf.write_shp([rings])
        shx = sf.write_shx(shp)
        dbf = sf.write_dbf(fields, rows)
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            (td / "t.shp").write_bytes(shp)
            (td / "t.shx").write_bytes(shx)
            (td / "t.dbf").write_bytes(dbf)
            layer = sf.validate_trio(td / "t.shp", td / "t.shx", td / "t.dbf")
            self.assertEqual(len(layer.records), 1)
            bbox, recs = sf.parse_shp(shp, "t.shp")
            self.assertEqual(len(recs[0]["rings"]), 2)  # outer + hole
            self.assertEqual(recs[0]["rings"][1][0], recs[0]["rings"][1][-1])
            # Exported DBF numeric formatting round-trips.
            _, _, _, drecs, _ = sf.parse_dbf(dbf, "t.dbf")
            self.assertEqual(drecs[0]["attrs"]["面积"], "1234.56")

    def test_renumber_and_rebuild_after_delete(self):
        rings = [
            [[(0, 0), (1, 0), (1, 1), (0, 1), (0, 0)]],
            [[(10, 10), (11, 10), (11, 11), (10, 11), (10, 10)]],
            [[(20, 20), (21, 20), (21, 21), (20, 21), (20, 20)]],
        ]
        shp = sf.write_shp(rings)
        recs = list(sf.iter_shp_headers(shp))
        self.assertEqual([r["rec_no"] for r in recs], [1, 2, 3])

    def test_normalize_polygon_autocloses(self):
        rings = sf.normalize_polygon({"type": "Polygon", "coordinates": [[
            [0, 0], [1, 0], [1, 1], [0, 1]]]})
        self.assertEqual(rings[0][0], rings[0][-1])
        with self.assertRaises(sf.GeometryError):
            sf.normalize_polygon({"type": "Point", "coordinates": [1, 2]})


class StreamingZipTests(unittest.TestCase):
    def test_zip_members_roundtrip(self):
        buf = io.BytesIO()
        zw = StreamingZip(buf)
        zw.start_member("a.shp")
        zw.write(b"hello shape")
        zw.finish_member()
        zw.start_member("a.dbf")
        zw.write(b"x" * 100000)
        zw.finish_member()
        zw.finish()
        raw = buf.getvalue()
        zf = zipfile.ZipFile(io.BytesIO(raw))
        self.assertEqual(zf.testzip(), None)
        self.assertEqual(zf.read("a.shp"), b"hello shape")
        self.assertEqual(zf.read("a.dbf"), b"x" * 100000)
        self.assertEqual(zf.namelist(), ["a.shp", "a.dbf"])


class ParcelCodeEncodingTests(unittest.TestCase):
    """Regression tests for the parcel-code read/write fixes."""

    CODE_FIELD_OBJ = sf.Field("地块编码", "C", 12)

    def test_residual_gb18030_byte_rejected_with_offset(self):
        # 11 ASCII bytes followed by a dangling lead byte 0x81 in a C(12) field.
        raw = b"DK20260001X" + b"\x81"
        with self.assertRaises(UnicodeDecodeError) as cm:
            sf.strict_decode_field(raw, "gb18030")
        self.assertEqual(cm.exception.start, 11)
        # NUL bytes are rejected even though strict gb18030 would accept them.
        with self.assertRaises(UnicodeDecodeError) as cm:
            sf.strict_decode_field(b"DK20260001\x00 ", "gb18030")
        self.assertEqual(cm.exception.start, 10)

    def test_code_may_fill_field_exactly(self):
        padded = sf.check_code_roundtrip("DK20260001AB", self.CODE_FIELD_OBJ, "gb18030")
        self.assertEqual(len(padded), 12)
        self.assertEqual(padded.rstrip(b" ").decode("gb18030"), "DK20260001AB")

    def test_over_width_code_rejected(self):
        with self.assertRaises(sf.GeometryError):
            sf.check_code_roundtrip("DK20260001ABC", self.CODE_FIELD_OBJ, "gb18030")  # 13 bytes
        with self.assertRaises(sf.GeometryError):
            sf.check_code_roundtrip("地块地块地块地", self.CODE_FIELD_OBJ, "gb18030")  # 14 bytes

    def test_nul_code_rejected(self):
        with self.assertRaises(sf.GeometryError):
            sf.check_code_roundtrip("DK20260001\x00", self.CODE_FIELD_OBJ, "gb18030")

    def test_multibyte_code_roundtrip(self):
        padded = sf.check_code_roundtrip("地块001", self.CODE_FIELD_OBJ, "gb18030")
        self.assertEqual(padded.rstrip(b" ").decode("gb18030"), "地块001")

    def test_empty_numeric_field_keeps_fixed_width(self):
        # Regression: an empty N field used to emit zero bytes, shrinking the
        # record and shifting every later field/record out of alignment.
        fields = [sf.Field("地块编码", "C", 12), sf.Field("面积", "N", 12, 2)]
        rec = sf.serialize_dbf_record(fields, {"地块编码": "DK1", "面积": ""}, "gb18030")
        self.assertEqual(len(rec), 1 + 12 + 12)
        rec2 = sf.serialize_dbf_record(
            fields, {"地块编码": "DK2", "面积": "1234.56"}, "gb18030"
        )
        self.assertEqual(len(rec2), 1 + 12 + 12)

    def test_serializer_does_not_silently_replace(self):
        # A value wider than its C field must raise instead of silently
        # truncating or emitting replacement bytes that corrupt the key.
        fields = [sf.Field("地块编码", "C", 4)]
        with self.assertRaises(sf.ShapeValidationError):
            sf.serialize_dbf_record(fields, {"地块编码": "地块编码长"}, "gb18030")
        # An in-width multibyte value serializes and reads back exactly.
        rec = sf.serialize_dbf_record(
            [sf.Field("地块编码", "C", 12)], {"地块编码": "地块001"}, "gb18030"
        )
        self.assertEqual(rec[1:].rstrip(b" ").decode("gb18030"), "地块001")

    def test_dbf_with_residual_byte_is_rejected_at_file_offset(self):
        import tempfile
        d = ROOT / "samples" / "good"
        shp = (d / "parcels.shp").read_bytes()
        shx = (d / "parcels.shx").read_bytes()
        dbf = bytearray((d / "parcels.dbf").read_bytes())
        hlen = struct.unpack_from("<H", dbf, 8)[0]
        bad_offset = hlen + 1 + 11  # first record, code field, last byte
        dbf[hlen + 1 + 11] = 0x81
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            (td / "p.shp").write_bytes(shp)
            (td / "p.shx").write_bytes(shx)
            (td / "p.dbf").write_bytes(bytes(dbf))
            with self.assertRaises(sf.ShapeValidationError) as cm:
                sf.validate_trio(td / "p.shp", td / "p.shx", td / "p.dbf")
        err = cm.exception
        self.assertTrue(err.file.endswith(".dbf"))
        self.assertEqual(err.offset, bad_offset)
        self.assertIn("0x81", err.reason)


if __name__ == "__main__":
    unittest.main(verbosity=2)
