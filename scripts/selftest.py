#!/usr/bin/env python3
"""End-to-end verification for the parcel layer editing API.

Two modes:

* ``python3 scripts/selftest.py``
    Spawns the server itself on a free port with a fresh temp data dir and
    runs the FULL suite, including SIGKILL/restart persistence, /proc IO
    write-amplification and RSS/disk accounting.

* ``python3 scripts/selftest.py --base-url http://127.0.0.1:8080``
    Runs the black-box HTTP suite against an already running service
    (e.g. ``docker compose up``).  Process-level checks are skipped.

Exit code is 0 only if every check passes.
"""

from __future__ import annotations

import argparse
import http.client
import io
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(ROOT / "scripts"))

import shapefile as sf  # noqa: E402
import make_samples as ms  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, cond: bool, detail: str = "") -> bool:
    CHECKS.append((name, bool(cond), detail))
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f"  -> {detail}" if detail and not cond else ""))
    return bool(cond)


# ---------------------------------------------------------------------------
# HTTP client
# ---------------------------------------------------------------------------

class Client:
    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")
        u = urlparse(self.base)
        self.host = u.hostname or "127.0.0.1"
        self.port = u.port or (443 if u.scheme == "https" else 80)

    def request(self, method: str, path: str, body: bytes | None = None,
                headers: dict | None = None, timeout: int = 120):
        url = self.base + path
        req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def json(self, method: str, path: str, obj=None, raw: bytes | None = None,
             headers: dict | None = None):
        h = {"Content-Type": "application/json; charset=utf-8"}
        if headers:
            h.update(headers)
        data = raw if raw is not None else (json.dumps(obj, ensure_ascii=False).encode()
                                             if obj is not None else None)
        status, hdrs, body = self.request(method, path, data, h)
        try:
            return status, hdrs, json.loads(body.decode("utf-8"))
        except Exception:
            return status, hdrs, {"_raw": body[:500].decode("utf-8", "replace")}

    def multipart(self, path: str, files: list[tuple[str, str, bytes, str]],
                  fields: dict[str, str] | None = None, timeout: int = 300):
        boundary = "----selftest" + os.urandom(8).hex()
        buf = bytearray()
        for k, v in (fields or {}).items():
            buf += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n"
                    f"{v}\r\n").encode("utf-8")
        for field, filename, data, ctype in files:
            buf += (f"--{boundary}\r\nContent-Disposition: form-data; "
                    f"name=\"{field}\"; filename=\"{filename}\"\r\n"
                    f"Content-Type: {ctype}\r\n\r\n").encode("utf-8")
            buf += data + b"\r\n"
        buf += f"--{boundary}--\r\n".encode("ascii")
        return self.request("POST", path, bytes(buf),
                            {"Content-Type": f"multipart/form-data; boundary={boundary}"},
                            timeout=timeout)

    def import_dir(self, d: Path):
        files = []
        for ext, ctype in (("shp", "application/octet-stream"),
                           ("shx", "application/octet-stream"),
                           ("dbf", "application/octet-stream")):
            p = d / f"parcels.{ext}"
            files.append((ext, p.name, p.read_bytes(), ctype))
        return self.multipart("/api/v1/layers/import", files)


# ---------------------------------------------------------------------------
# process / accounting helpers
# ---------------------------------------------------------------------------

def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def wait_health(client: Client, timeout: float = 40.0) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            st, _, b = client.request("GET", "/health", timeout=5)
            if st == 200 and json.loads(b).get("status") == "ok":
                return True
        except Exception:
            pass
        time.sleep(0.25)
    return False


def io_write_bytes(pid: int) -> int:
    for line in Path(f"/proc/{pid}/io").read_text().splitlines():
        if line.startswith("write_bytes:"):
            return int(line.split(":")[1].strip())
    return -1


def rss_kb(pid: int) -> int:
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    except OSError:
        pass
    return -1


class RssSampler(threading.Thread):
    def __init__(self, pid: int):
        super().__init__(daemon=True)
        self.pid = pid
        self.max_rss = 0
        self._evt = threading.Event()

    def run(self):
        while not self._evt.is_set():
            self.max_rss = max(self.max_rss, rss_kb(self.pid))
            self._evt.wait(0.05)

    def stop(self):
        self._evt.set()
        self.join(timeout=2)


def dir_apparent_bytes(path: Path) -> int:
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            try:
                total += (Path(root) / f).stat().st_size
            except OSError:
                pass
    return total


# ---------------------------------------------------------------------------
# test suites
# ---------------------------------------------------------------------------

def test_health_and_index(c: Client):
    st, _, b = c.request("GET", "/health")
    check("GET /health 200", st == 200 and json.loads(b)["status"] == "ok", f"status={st}")
    st, _, b = c.request("GET", "/")
    check("GET / 返回 HTML 控制台", st == 200 and b"<!doctype html" in b.lower(), f"status={st}")
    st, _, b = c.request("GET", "/api/v1")
    check("GET /api/v1 给出端点目录", st == 200 and b"batches" in b, f"status={st}")


def test_bad_corpus(c: Client, manifest: dict) -> list[str]:
    st, _, payload = c.json("GET", "/api/v1/layers")
    before = len(payload["layers"])
    results = []
    for case in manifest["bad_cases"]:
        d = ROOT / case["dir"]
        st, _, body = c.import_dir(d)
        ok_status = st == 400
        detail = None
        try:
            payload = json.loads(body)
            detail = payload["error"]["details"][0]
        except Exception:
            payload = None
        ok_file = bool(detail) and detail.get("file", "").endswith(case["expect_file_ext"])
        ok_reason = bool(detail) and any(k in detail.get("reason", "") for k in case["reason_contains"])
        ok_off = bool(detail) and isinstance(detail.get("offset"), int)
        name = Path(case["dir"]).name
        check(f"坏样本拒收 {name}", ok_status and ok_file and ok_reason and ok_off,
              f"http={st} detail={detail}")
        results.append(name)
    st, _, payload = c.json("GET", "/api/v1/layers")
    after = len(payload["layers"])
    check("坏样本全部整份拒收且未创建图层", before == after, f"before={before} after={after}")
    return results


def test_good_import_and_schema(c: Client) -> str:
    st, _, b = c.import_dir(ROOT / "samples" / "good")
    payload = json.loads(b)
    check("导入好样本 201", st == 201 and payload["ok"], f"status={st} body={b[:300]}")
    lid = payload["layer"]["layer_id"]
    L = payload["layer"]
    check("识别唯一键 地块编码 与 GBK", L["code_field"] == "地块编码" and L["encoding"] == "gb18030",
          str({k: L.get(k) for k in ("code_field", "encoding")}))
    check("6 个面要素 / 版号 1 / 包围盒", L["record_count"] == 6 and L["version"] == 1
          and abs(L["bbox"][2] - 500250.0) < 1e-6 and abs(L["bbox"][3] - 3400215.0) < 1e-6,
          str(L["bbox"]))
    ftypes = {(f["name"], f["type"]) for f in L["fields"]}
    check("schema 含 C/N 字段", ("地块编码", "C") in ftypes and ("面积", "N") in ftypes, str(ftypes))
    return lid


def test_zip_import(c: Client) -> None:
    zip_bytes = (ROOT / "samples" / "good.zip").read_bytes()
    st, _, b = c.multipart("/api/v1/layers/import",
                           [("archive", "good.zip", zip_bytes, "application/zip")])
    p = json.loads(b)
    check("zip 三件套 multipart 导入", st == 201 and p.get("layer", {}).get("record_count") == 6,
          f"status={st} {b[:200]}")
    st, _, b = c.request("POST", "/api/v1/layers/import", zip_bytes,
                         {"Content-Type": "application/zip"})
    p = json.loads(b)
    check("原始 application/zip 上传导入", st == 201 and p.get("layer", {}).get("record_count") == 6,
          f"status={st} {b[:200]}")


def test_batch_lifecycle(c: Client, lid: str) -> None:
    b1 = {
        "order_no": "ORD-SELF-1",
        "operations": [
            {"op": "upsert", "parcel_code": "DK20260001",
             "geometry": {"type": "Polygon", "coordinates": [[
                 [500000, 3400000], [500080, 3400000], [500080, 3400070],
                 [500000, 3400070], [500000, 3400000]]]},
             "attributes": {"地块名称": "自检修改一号", "面积": 9999.99}},
            {"op": "upsert", "parcel_code": "DK20260007",
             "geometry": {"type": "Polygon", "coordinates": [[
                 [500300, 3400000], [500340, 3400000], [500340, 3400040],
                 [500300, 3400040], [500300, 3400000]]]},
             "attributes": {"地块名称": "自检新增七号", "地类代码": "0101", "面积": "1600.00"}},
            {"op": "delete", "parcel_code": "DK20260006"},
        ],
    }
    raw1 = json.dumps(b1, ensure_ascii=False).encode("utf-8")
    st, _, p = c.json("POST", f"/api/v1/layers/{lid}/batches", raw=raw1,
                      headers={"Content-Type": "application/json"})
    check("首批提交成功 version=2", st == 200 and p["batch"]["version"] == 2
          and p["batch"]["summary"] == {"upserted": 2, "deleted": 1,
                                        "codes": ["DK20260001", "DK20260007", "DK20260006"]},
          f"st={st} p={p}")

    st, _, p = c.json("POST", f"/api/v1/layers/{lid}/batches", raw=raw1,
                      headers={"Content-Type": "application/json"})
    check("同号原样重交返回原版号且 replay=true", st == 200 and p["batch"]["replayed"] is True
          and p["batch"]["version"] == 2, f"st={st} p={p}")

    changed = json.loads(raw1)
    changed["operations"][0]["attributes"]["面积"] = 1.0
    rawc = json.dumps(changed, ensure_ascii=False).encode("utf-8")
    st, _, p = c.json("POST", f"/api/v1/layers/{lid}/batches", raw=rawc,
                      headers={"Content-Type": "application/json"})
    check("同号内容变化返回 409", st == 409 and p["error"]["code"] == "ORDER_CONTENT_CONFLICT",
          f"st={st} p={p}")

    # Second distinct batch -> version 3
    b2 = {"order_no": "ORD-SELF-2",
          "operations": [{"op": "upsert", "parcel_code": "DK20260002",
                           "attributes": {"地块名称": "只改属性不动几何"}}]}
    st, _, p = c.json("POST", f"/api/v1/layers/{lid}/batches", obj=b2)
    check("第二批 version=3（属性-only 保留几何）", st == 200 and p["batch"]["version"] == 3,
          f"st={st} p={p}")
    st, _, p = c.json("GET", f"/api/v1/layers/{lid}/features/DK20260002")
    feat = p["feature"]
    check("属性-only 更新生效且几何保留（含孔洞 2 环）",
          feat["properties"]["地块名称"] == "只改属性不动几何"
          and len(feat["geometry"]["coordinates"]) == 2, str(feat.get("properties")))

    # Failed batches must not change version or state
    bad_cases = [
        ("缺少单号", {"operations": [{"op": "delete", "parcel_code": "DK20260003"}]}),
        ("空批次", {"order_no": "ORD-BAD-EMPTY", "operations": []}),
        ("删除不存在", {"order_no": "ORD-BAD-NOPE",
                        "operations": [{"op": "delete", "parcel_code": "NOT-EXIST"}]}),
        ("错误几何类型", {"order_no": "ORD-BAD-GEOM",
                          "operations": [{"op": "upsert", "parcel_code": "DK20260003",
                                          "geometry": {"type": "Point", "coordinates": [1, 2]}}]}),
        ("未知字段", {"order_no": "ORD-BAD-FIELD",
                      "operations": [{"op": "upsert", "parcel_code": "DK20260003",
                                       "attributes": {"不存在字段": "x"}}]}),
        ("数值溢出", {"order_no": "ORD-BAD-NUM",
                      "operations": [{"op": "upsert", "parcel_code": "DK20260003",
                                       "attributes": {"面积": "1234567890123"}}]}),
    ]
    for label, body in bad_cases:
        st, _, p = c.json("POST", f"/api/v1/layers/{lid}/batches", obj=body)
        check(f"非法批次被拒（{label}）", st == 400 and p.get("ok") is False,
              f"{label}: st={st} p={str(p)[:200]}")
    st, _, p = c.json("GET", f"/api/v1/layers/{lid}")
    check("失败批次后版号仍为 3（原子性）", p["layer"]["version"] == 3,
          f"version={p['layer']['version']}")

    # Order lookup
    st, _, p = c.json("GET", f"/api/v1/layers/{lid}/orders/ORD-SELF-1")
    check("单号回执查询", st == 200 and p["batch"]["version"] == 2, f"st={st}")

    # Feature state
    st, _, p = c.json("GET", f"/api/v1/layers/{lid}/features/DK20260001")
    f1 = p["feature"]
    check("DK1 属性+几何已更新", f1["properties"]["地块名称"] == "自检修改一号"
          and f1["properties"]["面积"] == "9999.99"
          and f1["geometry"]["coordinates"][0][2][1] == 3400070.0, str(f1["properties"]))
    st, _, _ = c.json("GET", f"/api/v1/layers/{lid}/features/DK20260006")
    check("DK6 已删除 -> 404", st == 404, f"st={st}")
    st, _, p = c.json("GET", f"/api/v1/layers/{lid}/features/DK20260007")
    check("DK7 新增可查", st == 200 and p["feature"]["properties"]["地块名称"] == "自检新增七号",
          f"st={st}")
    st, _, p = c.json("GET", f"/api/v1/layers/{lid}/features?limit=3&offset=0")
    check("分页 FeatureCollection", st == 200 and p["total"] == 6 and len(p["features"]) == 3
          and p["type"] == "FeatureCollection", f"total={p.get('total')} n={len(p.get('features', []))}")
    return raw1


def test_download_current(c: Client, lid: str, expected_version: int = 3) -> dict:
    st, hdrs, body = c.request("GET", f"/api/v1/layers/{lid}/download", timeout=120)
    check("下载当前版本 zip 200", st == 200 and body[:2] == b"PK", f"st={st}")
    check("下载响应头带版本号", hdrs.get("X-Layer-Version") == str(expected_version),
          f"hdr={hdrs.get('X-Layer-Version')}")
    zf = zipfile.ZipFile(io.BytesIO(body))
    names = zf.namelist()
    check("zip 含三件套", any(n.endswith(".shp") for n in names)
          and any(n.endswith(".shx") for n in names) and any(n.endswith(".dbf") for n in names),
          str(names))
    shp = zf.read(next(n for n in names if n.endswith(".shp")))
    shx = zf.read(next(n for n in names if n.endswith(".shx")))
    dbf = zf.read(next(n for n in names if n.endswith(".dbf")))
    bbox, recs = sf.parse_shp(shp, "out.shp")
    entries = sf.parse_shx(shx, "out.shx", recs)
    fields, cf, enc, drecs, n = sf.parse_dbf(dbf, "out.dbf")
    nos = [r["recno"] for r in recs]
    codes = [r["code"] for r in drecs]
    check("导出记录号连续 1..N", nos == list(range(1, len(nos) + 1)), str(nos))
    check("导出条数三件套一致（6：6-1删+1增）", len(recs) == 6 and n == 6 and len(entries) == 6,
          f"shp={len(recs)} shx={len(entries)} dbf={n}")
    check("删除后顺序与重算包围盒正确",
          codes == ["DK20260001", "DK20260002", "DK20260003", "DK20260004",
                    "DK20260005", "DK20260007"]
          and abs(bbox[2] - 500340.0) < 1e-6 and abs(bbox[3] - 3400170.0) < 1e-6,
          f"codes={codes} bbox={bbox}")
    # Re-validate the exported trio through the strict importer logic.
    with tempfile.TemporaryDirectory(prefix="export-check-") as td:
        td = Path(td)
        (td / "x.shp").write_bytes(shp)
        (td / "x.shx").write_bytes(shx)
        (td / "x.dbf").write_bytes(dbf)
        try:
            v = sf.validate_trio(td / "x.shp", td / "x.shx", td / "x.dbf")
            check("导出的三件套能通过严格校验", len(v.records) == 6, "")
        except sf.ShapeValidationError as e:
            check("导出的三件套能通过严格校验", False, str(e))
    return {"zip": body, "codes": codes, "bbox": bbox}


def test_slow_download_pinning(c: Client, big_lid: str, target_code: str) -> None:
    """Slow client holds the download open while a batch commits; the zip must
    be the version at download start."""
    conn = http.client.HTTPConnection(c.host, c.port, timeout=180)
    try:
        conn.request("GET", f"/api/v1/layers/{big_lid}/download",
                     headers={"Accept-Encoding": "identity"})
        resp = conn.getresponse()
        check("慢下载响应 200", resp.status == 200, f"status={resp.status}")
        v_start = int(resp.getheader("X-Layer-Version"))
        # Drain a prefix slowly to keep the stream (and its pinned snapshot) alive.
        prefix = b""
        deadline = time.time() + 15
        while len(prefix) < 120_000 and time.time() < deadline:
            chunk = resp.read(8192)
            if not chunk:
                break
            prefix += chunk
            time.sleep(0.02)
        check("慢下载已开始传输（读到前缀）", len(prefix) > 10_000, f"prefix={len(prefix)}")

        # Edit the target parcel while the download is still streaming.
        new_name = "PINNED-DURING-DOWNLOAD"
        batch = {"order_no": "ORD-PIN-SLOW",
                 "operations": [{"op": "upsert", "parcel_code": target_code,
                                 "attributes": {"地块名称": new_name}}]}
        st, _, p = c.json("POST", f"/api/v1/layers/{big_lid}/batches", obj=batch)
        check("下载期间照常提交编辑", st == 200 and p["batch"]["version"] == v_start + 1,
              f"st={st} p={p} v_start={v_start}")

        rest = resp.read()
        body = prefix + rest
        conn.close()
    except Exception as exc:
        try:
            conn.close()
        except Exception:
            pass
        check("慢下载钉版测试无异常", False, repr(exc))
        return

    try:
        zf = zipfile.ZipFile(io.BytesIO(body))
        dbf = zf.read(next(n for n in zf.namelist() if n.endswith(".dbf")))
        fields, _, _, drecs, _ = sf.parse_dbf(dbf, "snap.dbf")
        names = {r["code"]: r["attrs"].get("地块名称") for r in drecs}
        check("慢下载拿到的是开始时刻版本（旧名称）",
              names.get(target_code) != new_name and names.get(target_code, "").startswith("大规模"),
              f"target name in snapshot={names.get(target_code)!r}")
    except Exception as exc:
        check("慢下载 zip 可解析且为钉住版本", False, repr(exc))

    # A fresh fast download must contain the new version.
    st, hdrs, body2 = c.request("GET", f"/api/v1/layers/{big_lid}/download", timeout=180)
    v_now = int(hdrs.get("X-Layer-Version"))
    zf2 = zipfile.ZipFile(io.BytesIO(body2))
    dbf2 = zf2.read(next(n for n in zf2.namelist() if n.endswith(".dbf")))
    _, _, _, drecs2, _ = sf.parse_dbf(dbf2, "now.dbf")
    now_name = next(r["attrs"].get("地块名称") for r in drecs2 if r["code"] == target_code)
    check("下载结束后的新下载反映新版本", v_now == v_start + 1 and now_name == new_name,
          f"v_now={v_now} name={now_name!r}")


# ---------------------------------------------------------------------------
# process-level suite (spawned server only)
# ---------------------------------------------------------------------------

def run_process_suite(base_url: str, data_dir: Path, server_pid: int,
                      small_lid: str, big_lid: str):
    c = Client(base_url)

    # ---- RSS during a large streaming download -------------------------
    pid = server_pid
    base_rss = rss_kb(pid)
    sampler = RssSampler(pid)
    sampler.start()
    st, hdrs, body = c.request("GET", f"/api/v1/layers/{big_lid}/download", timeout=300)
    sampler.stop()
    growth_kb = sampler.max_rss - base_rss
    check("大图层下载成功", st == 200 and body[:2] == b"PK", f"st={st} bytes={len(body)}")
    check("导出内存不随图层增长（RSS 峰值增量 < 120 MiB）", growth_kb < 120 * 1024,
          f"base_rss={base_rss}kB max={sampler.max_rss}kB growth={growth_kb/1024:.1f}MiB "
          f"zip={len(body)/1e6:.1f}MB")
    print(f"[INFO] 流式下载 RSS base={base_rss/1024:.1f}MiB peak={sampler.max_rss/1024:.1f}MiB "
          f"growth={growth_kb/1024:.1f}MiB, zip={len(body)/1e6:.2f}MB")

    # ---- write amplification for one parcel edit -------------------------
    target = "DKL000001"
    def one_edit(order):
        before = io_write_bytes(pid)
        batch = {"order_no": order,
                 "operations": [{"op": "upsert", "parcel_code": target,
                                 "attributes": {"地块名称": f"WRITEAMP-{order}"}}]}
        st, _, p = c.json("POST", f"/api/v1/layers/{big_lid}/batches", obj=batch)
        after = io_write_bytes(pid)
        time.sleep(0.2)
        after2 = io_write_bytes(pid)
        return st, p, max(after - before, after2 - before)
    st, p, delta_big = one_edit("ORD-WAMP-BIG-1")
    check("大图层单地块编辑成功", st == 200, f"st={st} p={p}")
    check("改一个地块写盘量不随图层增长（< 2 MiB）", 0 <= delta_big < 2 * 1024 * 1024,
          f"write_bytes delta={delta_big} ({delta_big/1024:.1f} KiB)")

    st, _, p = c.json("POST", f"/api/v1/layers/{small_lid}/batches",
                      obj={"order_no": "ORD-WAMP-SMALL-1",
                           "operations": [{"op": "upsert", "parcel_code": "DK20260003",
                                           "attributes": {"地块名称": "写放大对照"}}]})
    before = io_write_bytes(pid)
    st, _, p = c.json("POST", f"/api/v1/layers/{small_lid}/batches",
                      obj={"order_no": "ORD-WAMP-SMALL-2",
                           "operations": [{"op": "upsert", "parcel_code": "DK20260004",
                                           "attributes": {"地块名称": "写放大对照2"}}]})
    after = io_write_bytes(pid)
    check("小图层单地块编辑写盘量同样很小（< 2 MiB）", 0 <= after - before < 2 * 1024 * 1024,
          f"delta={after-before}")
    print(f"[INFO] 单地块编辑 write_bytes 增量: 大图层 {delta_big/1024:.1f} KiB")

    # ---- disk footprint bound ------------------------------------------
    small_summary = c.json("GET", f"/api/v1/layers/{small_lid}")[2]["layer"]
    big_summary = c.json("GET", f"/api/v1/layers/{big_lid}")[2]["layer"]
    s_small = small_summary["base_total_bytes"]
    s_big = big_summary["base_total_bytes"]
    small_dir = data_dir / "layers" / small_lid
    big_dir = data_dir / "layers" / big_lid
    use_small = dir_apparent_bytes(small_dir)
    use_big = dir_apparent_bytes(big_dir)
    check("空闲卷占用：小图层目录 ≤ 2×三件套 + 4MiB",
          use_small <= 2 * s_small + 4 * 1024 * 1024,
          f"used={use_small} S={s_small} budget={2*s_small+4*1024*1024}")
    check("空闲卷占用：大图层目录 ≤ 2×三件套 + 4MiB",
          use_big <= 2 * s_big + 4 * 1024 * 1024,
          f"used={use_big} ({use_big/1e6:.2f}MB) S={s_big} ({s_big/1e6:.2f}MB) "
          f"budget={2*s_big+4*1024*1024} ({(2*s_big+4*1024*1024)/1e6:.2f}MB)")
    total_use = dir_apparent_bytes(data_dir)
    check("数据目录总占用 ≤ 2×全部三件套总长 + 4MiB",
          total_use <= 2 * (s_small + s_big) + 4 * 1024 * 1024,
          f"total={total_use/1e6:.2f}MB baseS={(s_small+s_big)/1e6:.2f}MB")
    budget_bytes = 2 * (s_small + s_big) + 4 * 1024 * 1024
    print(f"[INFO] 磁盘占用: 小图层 dir={use_small/1024:.1f}KiB S={s_small}B; "
          f"大图层 dir={use_big/1e6:.2f}MB S={s_big/1e6:.2f}MB; "
          f"data 总={total_use/1e6:.2f}MB 预算={budget_bytes/1e6:.2f}MB")

    # ---- SIGKILL / restart / version continuation -----------------------
    return restart_suite(c, data_dir, small_lid)


def restart_suite(c: Client, data_dir: Path, lid: str):
    """Kill -9 the server three times and restart on the same data dir/port.

    Returns the last spawned Popen so the runner can tear it down.
    """
    port = c.port
    st, _, p0 = c.json("GET", f"/api/v1/layers/{lid}")
    base_version = int(p0["layer"]["version"])
    batches = [
        ("ORD-KILL-1", {"order_no": "ORD-KILL-1",
                        "operations": [{"op": "upsert", "parcel_code": "DK20260001",
                                         "attributes": {"地块名称": "重启前一号"}}]},
         base_version + 1),
        ("ORD-KILL-2", {"order_no": "ORD-KILL-2",
                        "operations": [{"op": "delete", "parcel_code": "DK20260005"}]},
         base_version + 2),
        ("ORD-KILL-3", {"order_no": "ORD-KILL-3",
                        "operations": [{"op": "upsert", "parcel_code": "DK20260009",
                                        "geometry": {"type": "Polygon", "coordinates": [[
                                            [500400, 3400000], [500430, 3400000],
                                            [500430, 3400030], [500400, 3400030],
                                            [500400, 3400000]]]},
                                        "attributes": {"地块名称": "重启前新增九号",
                                                        "地类代码": "0101", "面积": "900.00"}}]},
         base_version + 3),
    ]
    raw_store = {}
    for no, body, ver in batches:
        raw = json.dumps(body, ensure_ascii=False).encode()
        raw_store[no] = raw
        st, _, p = c.json("POST", f"/api/v1/layers/{lid}/batches", raw=raw,
                           headers={"Content-Type": "application/json"})
        check(f"重启前批次 {no} 回执版本 v{ver}", st == 200 and p["batch"]["version"] == ver,
              f"st={st} p={p}")

    server_pid = int((data_dir / "server.pid").read_text()) if (data_dir / "server.pid").exists() else None
    # The runner passes the live process via global; simpler: find pid by port.
    pid = find_pid_on_port(port) or server_pid
    check("定位到服务进程用于强停", pid is not None, f"pid={pid}")

    expected_next = base_version + 4
    last_proc = None
    for restart_i in range(3):
        os.kill(pid, signal.SIGKILL)
        try:
            os.waitpid(pid, 0)
        except (ChildProcessError, ProcessLookupError):
            pass
        time.sleep(0.5)
        log = open(data_dir.parent / f"server-restart-{restart_i}.log", "wb")
        env = os.environ.copy()
        env["PARCEL_DATA_DIR"] = str(data_dir)
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "app" / "server.py"),
             "--port", str(port), "--data-dir", str(data_dir)],
            stdout=log, stderr=subprocess.STDOUT, cwd=str(ROOT), env=env,
        )
        last_proc = proc
        (data_dir / "server.pid").write_text(str(proc.pid))
        new_c = Client(c.base)
        if not wait_health(new_c, timeout=40):
            check(f"第 {restart_i+1} 次重启后健康", False,
                  (data_dir.parent / f"server-restart-{restart_i}.log").read_text(errors="replace")[-800:])
            return last_proc
        check(f"第 {restart_i+1} 次强停重启后服务可用", True)

        # Acked orders replay to their original versions.
        for no, _, ver in batches:
            st, _, p = new_c.json("POST", f"/api/v1/layers/{lid}/batches",
                                   raw=raw_store[no],
                                   headers={"Content-Type": "application/json"})
            check(f"重启后单号 {no} 原样重交回 v{ver}",
                  st == 200 and p["batch"].get("replayed") is True
                  and p["batch"]["version"] == ver, f"st={st} p={p}")
        # New batch continues the version sequence.
        new_no = f"ORD-KILL-NEW-{restart_i+1}"
        body = {"order_no": new_no,
                "operations": [{"op": "upsert", "parcel_code": "DK20260002",
                                 "attributes": {"地块名称": f"重启{restart_i+1}后修改"}}]}
        st, _, p = new_c.json("POST", f"/api/v1/layers/{lid}/batches", obj=body)
        check(f"第 {restart_i+1} 次重启后版号续增为 v{expected_next}",
              st == 200 and p["batch"]["version"] == expected_next, f"st={st} p={p}")
        expected_next += 1
        pid = proc.pid

    # Final integrity: all acked effects survive.
    final_c = Client(c.base)
    st, _, p = final_c.json("GET", f"/api/v1/layers/{lid}/features/DK20260009")
    check("多次重启后新增地块仍在", st == 200 and p["feature"]["properties"]["地块名称"] == "重启前新增九号",
          f"st={st}")
    st, _, _ = final_c.json("GET", f"/api/v1/layers/{lid}/features/DK20260005")
    check("多次重启后删除仍生效", st == 404, f"st={st}")
    st, _, p = final_c.json("GET", f"/api/v1/layers/{lid}")
    check(f"版号最终为 v{base_version + 6}（导入 + 全部批次续增）",
          p["layer"]["version"] == base_version + 6,
          f"version={p['layer']['version']} expected={base_version + 6}")
    st, _, body = final_c.request("GET", f"/api/v1/layers/{lid}/download", timeout=120)
    zf = zipfile.ZipFile(io.BytesIO(body))
    dbf = zf.read(next(n for n in zf.namelist() if n.endswith(".dbf")))
    _, _, _, drecs, _ = sf.parse_dbf(dbf, "final.dbf")
    codes = [r["code"] for r in drecs]
    check("重启后导出仍为连续合法三件套（6 地块，含 DK9，不含 DK5/DK6）",
          len(drecs) == 6 and "DK20260009" in codes and "DK20260005" not in codes
          and "DK20260006" not in codes, f"codes={codes}")
    return last_proc


def find_pid_on_port(port: int) -> int | None:
    """Best-effort: find the PID listening on a TCP port via /proc + ss."""
    try:
        out = subprocess.run(["ss", "-ltnp"], capture_output=True, text=True, timeout=5).stdout
        for line in out.splitlines():
            if f":{port} " in line or f":{port}\t" in line:
                if "pid=" in line:
                    return int(line.split("pid=")[1].split(",")[0])
    except Exception:
        pass
    # Fallback: walk /proc for the server.py cmdline.
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            cmd = (proc / "cmdline").read_bytes().replace(b"\x00", b" ").decode(errors="replace")
            if "app/server.py" in cmd and f"--port {port}" in cmd:
                return int(proc.name)
        except OSError:
            continue
    return None


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def run_blackbox(base_url: str) -> int:
    c = Client(base_url)
    if not wait_health(c):
        print(f"server not healthy at {base_url}")
        return 2
    manifest = json.loads((ROOT / "samples" / "manifest.json").read_text(encoding="utf-8"))
    test_health_and_index(c)
    test_bad_corpus(c, manifest)
    lid = test_good_import_and_schema(c)
    test_zip_import(c)
    test_batch_lifecycle(c, lid)
    test_download_current(c, lid, expected_version=3)

    # Large layer for pinning / streaming checks.
    big_dir = Path(tempfile.mkdtemp(prefix="selftest-large-"))
    shp, shx, dbf = ms.build_large(3000, 24)
    ms.write_dir(big_dir, shp, shx, dbf)
    st, _, body = c.import_dir(big_dir)
    p = json.loads(body)
    check("导入 3000 地块大图层", st == 201 and p["layer"]["record_count"] == 3000,
          f"st={st} {body[:200]}")
    big_lid = p["layer"]["layer_id"]
    test_slow_download_pinning(c, big_lid, "DKL000001")
    shutil.rmtree(big_dir, ignore_errors=True)
    return 0 if all(ok for _, ok, _ in CHECKS) else 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=None,
                        help="test an already running server instead of spawning one")
    parser.add_argument("--keep-data", action="store_true")
    args = parser.parse_args()

    if args.base_url:
        rc = run_blackbox(args.base_url)
        print_summary()
        return rc

    tmp_root = Path(tempfile.mkdtemp(prefix="parcel-selftest-"))
    data_dir = tmp_root / "data"
    data_dir.mkdir()
    port = free_port()
    c = Client(f"http://127.0.0.1:{port}")
    log_f = open(tmp_root / "server.log", "wb")
    env = os.environ.copy()
    env["PARCEL_DATA_DIR"] = str(data_dir)
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "app" / "server.py"),
         "--port", str(port), "--data-dir", str(data_dir)],
        stdout=log_f, stderr=subprocess.STDOUT, cwd=str(ROOT), env=env,
    )
    (data_dir / "server.pid").write_text(str(proc.pid))
    try:
        if not wait_health(c):
            print("spawned server failed health; log:")
            print((tmp_root / "server.log").read_text(errors="replace")[-4000:])
            return 2
        print(f"[INFO] spawned server pid={proc.pid} port={port} data={data_dir}")

        manifest = json.loads((ROOT / "samples" / "manifest.json").read_text(encoding="utf-8"))
        test_health_and_index(c)
        test_bad_corpus(c, manifest)
        small_lid = test_good_import_and_schema(c)
        test_zip_import(c)
        test_batch_lifecycle(c, small_lid)
        test_download_current(c, small_lid, expected_version=3)

        big_dir = tmp_root / "large"
        shp, shx, dbf = ms.build_large(6000, 24)
        ms.write_dir(big_dir, shp, shx, dbf)
        st, _, body = c.import_dir(big_dir)
        p = json.loads(body)
        check("导入 6000 地块大图层", st == 201 and p["layer"]["record_count"] == 6000,
              f"st={st} {body[:200]}")
        big_lid = p["layer"]["layer_id"]
        test_slow_download_pinning(c, big_lid, "DKL000001")

        final_proc = run_process_suite(c.base, data_dir, proc.pid, small_lid, big_lid)

        print_summary()
        rc = 0 if all(ok for _, ok, _ in CHECKS) else 1
    finally:
        for p in (locals().get("final_proc"), proc):
            if p is None:
                continue
            try:
                p.send_signal(signal.SIGTERM)
                p.wait(timeout=8)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
        # Last-resort cleanup of any restarted server still bound to the port.
        try:
            leftover = find_pid_on_port(port)
            if leftover:
                os.kill(leftover, signal.SIGKILL)
        except Exception:
            pass
        log_f.close()
        if args.keep_data:
            print(f"[INFO] data kept at {tmp_root}")
        else:
            shutil.rmtree(tmp_root, ignore_errors=True)
    return rc


def print_summary():
    total = len(CHECKS)
    passed = sum(1 for _, ok, _ in CHECKS if ok)
    print("\n" + "=" * 72)
    print(f"SELFTEST SUMMARY: {passed}/{total} checks passed")
    failed = [n for n, ok, d in CHECKS if not ok]
    if failed:
        print("FAILED:")
        for n in failed:
            print("  -", n)
    print("=" * 72)


if __name__ == "__main__":
    raise SystemExit(main())
