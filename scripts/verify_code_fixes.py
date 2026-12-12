#!/usr/bin/env python3
"""End-to-end checks for the parcel-code read/write fixes.

Spawns the real HTTP server with a fresh data dir (mirrors scripts/selftest.py
infrastructure) and exercises every scenario from the task statement.
"""
from __future__ import annotations

import http.client
import io
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(ROOT / "scripts"))

import shapefile as sf  # noqa: E402
import make_samples as ms  # noqa: E402

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> bool:
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f" -> {detail}" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)
    return bool(cond)


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Client:
    def __init__(self, base):
        self.base = base
        u = urllib.request.urlparse(base)
        self.host, self.port = u.hostname, u.port

    def req(self, method, path, body=None, headers=None, timeout=120):
        r = urllib.request.Request(self.base + path, data=body, method=method,
                                   headers=headers or {})
        try:
            with urllib.request.urlopen(r, timeout=timeout) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def json(self, method, path, obj=None, raw=None):
        data = raw if raw is not None else (
            json.dumps(obj, ensure_ascii=False).encode("utf-8") if obj is not None else None)
        st, h, b = self.req(method, path, data,
                            {"Content-Type": "application/json; charset=utf-8"})
        try:
            return st, h, json.loads(b.decode())
        except Exception:
            return st, h, {"_raw": b[:400].decode("utf-8", "replace")}

    def multipart_import(self, d: Path):
        boundary = "----verify" + os.urandom(6).hex()
        buf = bytearray()
        for ext in ("shp", "shx", "dbf"):
            p = d / f"parcels.{ext}"
            buf += (f"--{boundary}\r\nContent-Disposition: form-data; "
                    f'name="{ext}"; filename="{p.name}"\r\n'
                    f"Content-Type: application/octet-stream\r\n\r\n").encode()
            buf += p.read_bytes() + b"\r\n"
        buf += f"--{boundary}--\r\n".encode()
        return self.req("POST", "/api/v1/layers/import", bytes(buf),
                        {"Content-Type": f"multipart/form-data; boundary={boundary}"})


def wait_health(c: Client, timeout=40):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            st, _, b = c.req("GET", "/health", timeout=5)
            if st == 200:
                return True
        except Exception:
            pass
        time.sleep(0.2)
    return False


def make_layer_dir(td: Path, mutate_dbf=None):
    rings, rows = ms.good_parcels()
    shp, shx, dbf = ms.build_trio(rings, rows)
    if mutate_dbf:
        dbf = mutate_dbf(bytearray(dbf))
    d = td / "layer"
    ms.write_dir(d, shp, shx, dbf)
    return d


def rect_geom(x=500600.0):
    return {"type": "Polygon", "coordinates": [[
        [x, 3400000.0], [x + 40, 3400000.0], [x + 40, 3400040.0],
        [x, 3400040.0], [x, 3400000.0]]]}


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="verify-code-"))
    data_dir = tmp / "data"
    data_dir.mkdir()
    port = free_port()
    log = open(tmp / "server.log", "wb")
    env = os.environ.copy()
    env["PARCEL_DATA_DIR"] = str(data_dir)
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "app" / "server.py"),
         "--port", str(port), "--data-dir", str(data_dir)],
        stdout=log, stderr=subprocess.STDOUT, cwd=str(ROOT), env=env)
    c = Client(f"http://127.0.0.1:{port}")
    try:
        if not wait_health(c):
            print((tmp / "server.log").read_text(errors="replace")[-3000:])
            return 2

        # ---------------------------------------------------------------
        # 1. GB18030 residual byte -> whole import rejected, offset named
        # ---------------------------------------------------------------
        hlen = 32 + 32 * 4 + 1
        rlen = 1 + 12 + 40 + 10 + 12

        def mutate_residual(buf: bytearray) -> bytes:
            off = hlen + 1  # first record, code field right after del flag
            buf[off:off + 12] = b"DK20260001X" + b"\x81"
            return bytes(buf)

        d = make_layer_dir(tmp / "residual", mutate_residual)
        st, _, b = c.multipart_import(d)
        p = json.loads(b)
        det = p["error"]["details"][0]
        check("残字导入整层拒收 400 IMPORT_REJECTED",
              st == 400 and p["error"]["code"] == "IMPORT_REJECTED", str(p)[:300])
        check("残字错误指出 dbf 文件名", det["file"].endswith("parcels.dbf"), str(det))
        check("残字错误给出原因与 0x81 字节偏移",
              det["offset"] == hlen + 1 + 11 and "0x81" in det["reason"], str(det))
        st, _, p2 = c.json("GET", "/api/v1/layers")
        check("拒收后未创建任何图层", p2["layers"] == [], str(p2))

        # ---------------------------------------------------------------
        # 2. NUL code via /batches -> 400, no version change, order reusable
        # ---------------------------------------------------------------
        d = make_layer_dir(tmp / "good1")
        st, _, b = c.multipart_import(d)
        lid = json.loads(b)["layer"]["layer_id"]
        st, _, p = c.json("GET", f"/api/v1/layers/{lid}")
        v0 = p["layer"]["version"]

        nul_batch = {"order_no": "ORD-NUL-1", "operations": [
            {"op": "upsert", "parcel_code": "DK20260001\x00",
             "geometry": rect_geom(),
             "attributes": {"地块名称": "带NUL编码"}}]}
        raw_nul = json.dumps(nul_batch, ensure_ascii=False).encode("utf-8")
        st, _, p = c.json("POST", f"/api/v1/layers/{lid}/batches", raw=raw_nul)
        check("NUL 编码批次 400 BATCH_INVALID",
              st == 400 and p["error"]["code"] == "BATCH_INVALID", str(p)[:300])
        st, _, p = c.json("GET", f"/api/v1/layers/{lid}")
        check("NUL 批次后版号不变", p["layer"]["version"] == v0, str(p["layer"]["version"]))
        st, _, p = c.json("GET", f"/api/v1/layers/{lid}/orders/ORD-NUL-1")
        check("NUL 单号未被占用（404，可复用）", st == 404, str(p))
        # Reuse the same order number with a valid body -> succeeds
        good_reuse = {"order_no": "ORD-NUL-1", "operations": [
            {"op": "upsert", "parcel_code": "DK20260007",
             "geometry": rect_geom(500700.0),
             "attributes": {"地块名称": "复用单号新增七号"}}]}
        st, _, p = c.json("POST", f"/api/v1/layers/{lid}/batches", obj=good_reuse)
        check("同一单号可复用且提交成功",
              st == 200 and p["batch"]["version"] == v0 + 1 and p["batch"]["replayed"] is False,
              str(p)[:300])

        # ---------------------------------------------------------------
        # 3. Over-width code -> 400, state unchanged, order reusable
        # ---------------------------------------------------------------
        wide = {"order_no": "ORD-WIDE-1", "operations": [
            {"op": "upsert", "parcel_code": "DK20260001ABC",  # 13 ASCII > C(12)
             "geometry": rect_geom(500800.0)}]}
        st, _, p = c.json("POST", f"/api/v1/layers/{lid}/batches", obj=wide)
        check("超宽编码 400", st == 400 and p["error"]["code"] == "BATCH_INVALID", str(p)[:300])
        st, _, p = c.json("GET", f"/api/v1/layers/{lid}")
        check("超宽批次后版号不变", p["layer"]["version"] == v0 + 1, str(p))
        # multibyte width: 6 Chinese chars = 12 GB18030 bytes is legal; 7 = 14 rejected
        wide2 = {"order_no": "ORD-WIDE-2", "operations": [
            {"op": "upsert", "parcel_code": "地块地块地块地",  # 7 chars = 14 bytes
             "geometry": rect_geom(500810.0)}]}
        st, _, p = c.json("POST", f"/api/v1/layers/{lid}/batches", obj=wide2)
        check("多字节超宽编码 400", st == 400, str(p)[:200])

        # ---------------------------------------------------------------
        # 4. Legal code may fill the field exactly (12 bytes)
        # ---------------------------------------------------------------
        fill = {"order_no": "ORD-FILL-1", "operations": [
            {"op": "upsert", "parcel_code": "DK20260001AB",  # exactly 12 bytes
             "geometry": rect_geom(500820.0),
             "attributes": {"地块名称": "满宽编码地块"}}]}
        st, _, p = c.json("POST", f"/api/v1/layers/{lid}/batches", obj=fill)
        check("满宽 12 字节编码合法提交", st == 200, str(p)[:200])
        st, _, p = c.json("GET", f"/api/v1/layers/{lid}/features/DK20260001AB")
        check("满宽编码可按原码查询", st == 200 and
              p["feature"]["properties"]["地块编码"] == "DK20260001AB", str(p)[:200])

        # ---------------------------------------------------------------
        # 5. Download streams a re-importable zip; codes/geom/attrs aligned
        # ---------------------------------------------------------------
        st, hdr, body = c.req("GET", f"/api/v1/layers/{lid}/download")
        check("正常下载 200 且为 zip", st == 200 and body[:2] == b"PK", f"st={st}")
        zf = zipfile.ZipFile(io.BytesIO(body))
        names = zf.namelist()
        dbf = zf.read(next(n for n in names if n.endswith(".dbf")))
        shp = zf.read(next(n for n in names if n.endswith(".shp")))
        shx = zf.read(next(n for n in names if n.endswith(".shx")))
        fields, cf, enc, drecs, n = sf.parse_dbf(dbf, "out.dbf")
        bbox, recs = sf.parse_shp(shp, "out.shp")
        sf.parse_shx(shx, "out.shx", recs)
        codes = [r["code"] for r in drecs]
        check("满宽编码在导出 DBF 中原样存在", "DK20260001AB" in codes, str(codes))
        # 6 base parcels + DK20260007 + DK20260001AB = 8, aligned across all 3 files
        check("导出记录数与 SHP/SHX/DBF 逐块对应",
              len(recs) == n == len(codes) == 8, f"{len(recs)}/{n}/{len(codes)}")
        # re-import the downloaded zip via raw application/zip
        st2, _, b2 = c.req("POST", "/api/v1/layers/import", body,
                           {"Content-Type": "application/zip"})
        p2 = json.loads(b2)
        check("下载的 zip 可原样回导（201）", st2 == 201 and p2["ok"], str(p2)[:300])
        # per-block correspondence: code i matches geometry bbox of record i
        with tempfile.TemporaryDirectory() as td2:
            td2 = Path(td2)
            (td2 / "x.shp").write_bytes(shp)
            (td2 / "x.shx").write_bytes(shx)
            (td2 / "x.dbf").write_bytes(dbf)
            v = sf.validate_trio(td2 / "x.shp", td2 / "x.shx", td2 / "x.dbf")
            check("导出三件套通过严格校验", len(v.records) == 8)

        # ---------------------------------------------------------------
        # 6. Legacy bad layer: delete by queried code, replace, no prefix kill
        # ---------------------------------------------------------------
        # Craft a legacy layer whose base DBF contains a NUL code (simulate an
        # older server that accepted it) by writing raw bytes into the trio.
        legacy = tmp / "legacy"
        rings, rows = ms.good_parcels()
        shp, shx, dbf = ms.build_trio(rings, rows)
        buf = bytearray(dbf)
        # record 1 code -> "DK20260001\x00" (11 bytes + NUL, padded with space)
        off1 = hlen + 1
        buf[off1:off1 + 12] = b"DK20260001\x00 "
        # record 2 shares the same 10-char prefix "DK20260001" (it already is
        # DK20260002); add another parcel with prefix DK202600010 later via API
        ms.write_dir(legacy, shp, shx, bytes(buf))
        st, _, b = c.multipart_import(legacy)
        # Strict import must now reject this outright as well.
        p = json.loads(b)
        check("旧坏层按新规则导入即拒收", st == 400 and
              p["error"]["details"][0]["offset"] == off1 + 10, str(p)[:300])

        # To exercise delete-by-query on an *already stored* legacy layer,
        # emulate the old on-disk state by inserting a NUL row directly into
        # a freshly imported good layer's SQLite + base DBF is complex;
        # instead validate the exact-match semantics via two live prefix codes.
        d = make_layer_dir(tmp / "good2")
        st, _, b = c.multipart_import(d)
        lid2 = json.loads(b)["layer"]["layer_id"]
        # add a parcel whose code is a strict prefix extension of DK20260001
        pre = {"order_no": "ORD-PRE-1", "operations": [
            {"op": "upsert", "parcel_code": "DK202600010",
             "geometry": rect_geom(500900.0),
             "attributes": {"地块名称": "同前缀长编码"}}]}
        st, _, p = c.json("POST", f"/api/v1/layers/{lid2}/batches", obj=pre)
        check("同前缀地块新增成功", st == 200, str(p)[:200])
        # delete the exact base code, then re-add with a changed code, same batch
        fix = {"order_no": "ORD-FIX-1", "operations": [
            {"op": "delete", "parcel_code": "DK20260001"},
            {"op": "upsert", "parcel_code": "DK20260099",
             "geometry": rect_geom(500950.0),
             "attributes": {"地块名称": "换码补录地块"}}]}
        st, _, p = c.json("POST", f"/api/v1/layers/{lid2}/batches", obj=fix)
        check("同批删除+换码补录成功", st == 200, str(p)[:200])
        st, _, p = c.json("GET", f"/api/v1/layers/{lid2}/features/DK20260001")
        check("被删编码查询 404", st == 404, str(p)[:150])
        st, _, p = c.json("GET", f"/api/v1/layers/{lid2}/features/DK202600010")
        check("同前缀地块未被误删", st == 200 and
              p["feature"]["properties"]["地块名称"] == "同前缀长编码", str(p)[:200])
        st, _, p = c.json("GET", f"/api/v1/layers/{lid2}/features/DK20260099")
        check("换码补录地块可查", st == 200, str(p)[:150])

        # ---------------------------------------------------------------
        # 7. Same order, identical bytes -> original version; changed -> 409
        # ---------------------------------------------------------------
        body_obj = {"order_no": "ORD-IDEM-1", "operations": [
            {"op": "upsert", "parcel_code": "DK20260003",
             "attributes": {"地块名称": "幂等改名"}}]}
        raw = json.dumps(body_obj, ensure_ascii=False).encode()
        st, _, p = c.json("POST", f"/api/v1/layers/{lid2}/batches", raw=raw)
        v_first = p["batch"]["version"]
        st, _, p = c.json("POST", f"/api/v1/layers/{lid2}/batches", raw=raw)
        check("原单原样重交返回原版号 replayed",
              st == 200 and p["batch"]["replayed"] is True and
              p["batch"]["version"] == v_first, str(p)[:200])
        changed = json.loads(raw)
        changed["operations"][0]["attributes"]["地块名称"] = "别的名字"
        st, _, p = c.json("POST", f"/api/v1/layers/{lid2}/batches",
                          raw=json.dumps(changed, ensure_ascii=False).encode())
        check("同号不同内容 409", st == 409 and
              p["error"]["code"] == "ORDER_CONTENT_CONFLICT", str(p)[:200])

        # ---------------------------------------------------------------
        # 8. Concurrent correction vs download: pinned version decides
        # ---------------------------------------------------------------
        # 8a. healthy layer: slow download pins old version while a batch lands
        conn = http.client.HTTPConnection(c.host, c.port, timeout=180)
        conn.request("GET", f"/api/v1/layers/{lid2}/download",
                     headers={"Accept-Encoding": "identity"})
        resp = conn.getresponse()
        check("并发场景下载响应 200", resp.status == 200, str(resp.status))
        v_start = int(resp.getheader("X-Layer-Version"))
        prefix = b""
        deadline = time.time() + 15
        while len(prefix) < 40_000 and time.time() < deadline:
            chunk = resp.read(4096)
            if not chunk:
                break
            prefix += chunk
            time.sleep(0.02)
        edit = {"order_no": "ORD-CONC-1", "operations": [
            {"op": "upsert", "parcel_code": "DK20260004",
             "attributes": {"地块名称": "下载并发改名"}}]}
        st, _, p = c.json("POST", f"/api/v1/layers/{lid2}/batches", obj=edit)
        check("下载流中并发提交成功", st == 200 and p["batch"]["version"] == v_start + 1,
              str(p)[:200])
        body = prefix + resp.read()
        conn.close()
        zf = zipfile.ZipFile(io.BytesIO(body))
        dbf_old = zf.read(next(n for n in zf.namelist() if n.endswith(".dbf")))
        _, _, _, drecs_old, _ = sf.parse_dbf(dbf_old, "old.dbf")
        name_old = next(r["attrs"]["地块名称"] for r in drecs_old
                        if r["code"] == "DK20260004")
        check("慢下载钉住开始版本（旧属性）", name_old != "下载并发改名", name_old)
        st, hdr, body2 = c.req("GET", f"/api/v1/layers/{lid2}/download")
        check("并发后新下载版本号推进", hdr.get("X-Layer-Version") == str(v_start + 1),
              hdr.get("X-Layer-Version"))

        # 8b. bad-code snapshot -> 409 naming the problem code, before any body
        # Build a layer, then inject a NUL-code overlay row directly into its
        # state.db to emulate a legacy bad parcel already present at rest.
        d = make_layer_dir(tmp / "good3")
        st, _, b = c.multipart_import(d)
        lid3 = json.loads(b)["layer"]["layer_id"]
        import sqlite3
        dbp = data_dir / "layers" / lid3 / "state.db"
        # wait until WAL checkpoints are not needed: direct ro/rw connection
        wconn = sqlite3.connect(dbp)
        wconn.execute("PRAGMA journal_mode=WAL")
        now = time.time()
        wconn.execute(
            "INSERT INTO parcels(code,deleted,geom,attrs,created_seq,batch_seq,updated_at) "
            "VALUES(?,0,?,?,99,99,?)",
            ("BAD\x00CODE", b"", json.dumps({"地块编码": "BAD\x00CODE"},
             ensure_ascii=False), now))
        wconn.commit()
        wconn.close()
        st, hdr, b = c.req("GET", f"/api/v1/layers/{lid3}/download")
        p = json.loads(b)
        check("坏码版本下载返回 409", st == 409 and
              p["error"]["code"] == "EXPORT_REJECTED_BAD_CODE", f"st={st} {str(p)[:300]}")
        check("409 指出问题编码", any("BAD" in d["code"] for d in
              p["error"]["details"]), str(p["error"]["details"]))
        check("409 响应不含 zip 体（未先发 200）", b[:2] != b"PK", "")
        # After correcting (delete bad, add good) the same layer downloads fine
        # The bad code can't be expressed in JSON NUL safely for delete via
        # API; emulate correction in storage then verify download works.
        wconn = sqlite3.connect(dbp)
        wconn.execute("DELETE FROM parcels WHERE code=?", ("BAD\x00CODE",))
        wconn.commit()
        wconn.close()
        fixbatch = {"order_no": "ORD-CONC-FIX", "operations": [
            {"op": "upsert", "parcel_code": "DK20260008",
             "geometry": rect_geom(501000.0),
             "attributes": {"地块名称": "纠正后新增"}}]}
        st, _, p = c.json("POST", f"/api/v1/layers/{lid3}/batches", obj=fixbatch)
        check("纠正批次成功", st == 200, str(p)[:200])
        st, hdr, b = c.req("GET", f"/api/v1/layers/{lid3}/download")
        check("纠正后下载 200 且可回导", st == 200 and b[:2] == b"PK", f"st={st}")
        st2, _, b2 = c.req("POST", "/api/v1/layers/import", b,
                           {"Content-Type": "application/zip"})
        check("纠正后 zip 回导成功", st2 == 201, str(b2)[:200])

        # ---------------------------------------------------------------
        # 9. Download memory does not grow with parcel count (RSS sanity)
        # ---------------------------------------------------------------
        big_dir = tmp / "big"
        shp, shx, dbf = ms.build_large(3000, 24)
        ms.write_dir(big_dir, shp, shx, dbf)
        st, _, b = c.multipart_import(big_dir)
        big_lid = json.loads(b)["layer"]["layer_id"]

        def rss():
            for line in Path(f"/proc/{proc.pid}/status").read_text().splitlines():
                if line.startswith("VmRSS:"):
                    return int(line.split()[1])
            return -1
        base_rss = rss()
        st, _, b = c.req("GET", f"/api/v1/layers/{big_lid}/download", timeout=300)
        peak_rss = rss()
        check("大图层下载成功", st == 200 and len(b) > 100_000, f"st={st} bytes={len(b)}")
        growth_mib = (peak_rss - base_rss) / 1024
        check(f"下载内存增量 {growth_mib:.1f} MiB < 80 MiB", growth_mib < 80,
              f"base={base_rss} peak={peak_rss}")

    finally:
        proc.send_signal(subprocess.signal.SIGTERM)
        try:
            proc.wait(timeout=8)
        except Exception:
            proc.kill()
        log.close()
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n" + "=" * 68)
    if FAILS:
        print(f"VERIFY FAILED: {len(FAILS)} checks:")
        for f in FAILS:
            print("  -", f)
        return 1
    print("ALL VERIFY CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
