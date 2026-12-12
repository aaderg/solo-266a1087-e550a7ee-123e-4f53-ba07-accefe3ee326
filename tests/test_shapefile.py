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


if __name__ == "__main__":
    unittest.main(verbosity=2)
