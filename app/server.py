"""Parcel layer editing HTTP API — stdlib-only, threaded, Docker-friendly.

Run locally:
    python3 app/server.py --data-dir ./data --port 8080

Environment overrides: PARCEL_HOST, PARCEL_PORT, PARCEL_DATA_DIR,
PARCEL_ACCESS_LOG (1 to enable the default access log).
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import traceback
import uuid
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

try:  # dual invocation: ``python -m app.server`` vs ``python app/server.py``
    from . import shapefile as sf
    from .errors import ApiError
    from .multipart import collect_trio, parse_multipart, stream_raw_to_file
    from .storage import LayerStore
    from .zipstream import ChunkedSink, StreamingZip
except ImportError:  # pragma: no cover
    import shapefile as sf
    from errors import ApiError
    from multipart import collect_trio, parse_multipart, stream_raw_to_file
    from storage import LayerStore
    from zipstream import ChunkedSink, StreamingZip

MAX_JSON_BYTES = int(os.environ.get("PARCEL_MAX_JSON_MB", "256")) * 1024 * 1024

INDEX_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>地块图层编辑 API</title>
<style>
body{font-family:system-ui,"Noto Sans CJK SC","Microsoft YaHei",sans-serif;margin:0;background:#f5f6f8;color:#1f2933}
header{background:#14532d;color:#fff;padding:18px 28px}
main{max-width:980px;margin:24px auto;padding:0 20px}
.card{background:#fff;border:1px solid #e2e8f0;border-radius:10px;padding:20px 22px;margin-bottom:20px;box-shadow:0 1px 2px rgba(0,0,0,.04)}
h1{margin:0;font-size:20px} h2{font-size:16px;margin:0 0 12px}
code,pre{background:#f1f5f9;border-radius:6px} code{padding:2px 6px;font-size:13px}
pre{padding:12px;overflow:auto;font-size:12.5px;line-height:1.55}
button{background:#15803d;color:#fff;border:0;border-radius:7px;padding:9px 18px;font-size:14px;cursor:pointer}
button:hover{background:#166534} input[type=file]{margin:6px 0 12px;display:block}
table{border-collapse:collapse;width:100%;font-size:13px} td,th{border-bottom:1px solid #eef2f7;padding:7px 8px;text-align:left}
.muted{color:#64748b;font-size:13px} .ok{color:#15803d}.err{color:#b91c1c;white-space:pre-wrap}
a{color:#1d4ed8}
</style></head><body>
<header><h1>地块图层编辑 HTTP API</h1><div class="muted" style="color:#bbf7d0">
ESRI Shapefile 面要素（类型 5）· dBASE III C/N · 地块编码唯一键 · 批次原子提交 · 单号幂等</div></header>
<main>
<section class="card"><h2>① 导入三件套（.shp / .shx / .dbf）</h2>
<form id="imp">
<input type="file" name="shp" accept=".shp" required>
<input type="file" name="shx" accept=".shx" required>
<input type="file" name="dbf" accept=".dbf" required>
<button type="submit">校验并导入</button>
<span class="muted">也可只选一个 .zip（内含三件套）</span>
<input type="file" name="archive" accept=".zip" style="display:none">
</form>
<pre id="impout" class="muted">等待导入…</pre></section>
<section class="card"><h2>② 已导入图层</h2>
<table><thead><tr><th>layer_id</th><th>名称</th><th>版号</th><th>地块数</th><th>编码字段</th><th>下载</th></tr></thead>
<tbody id="layers"><tr><td colspan=6 class="muted">加载中…</td></tr></tbody></table></section>
<section class="card"><h2>API 速览</h2>
<pre>POST /api/v1/layers/import            multipart: shp/shx/dbf 或 zip
GET  /api/v1/layers                    图层列表
GET  /api/v1/layers/{id}               元数据 / schema / 当前包围盒
GET  /api/v1/layers/{id}/features?code=DK001   单个地块 GeoJSON
GET  /api/v1/layers/{id}/features?limit=200&amp;offset=0
POST /api/v1/layers/{id}/batches       {"order_no":"...","operations":[...]}
GET  /api/v1/layers/{id}/orders/{no}   单号回执
GET  /api/v1/layers/{id}/download      当前开始时刻版本的三件套 zip（流式）
GET  /health</pre>
<p class="muted">完整说明见仓库 <code>README.md</code>；坏样本在 <code>samples/bad/</code>，自检：
<code>python3 scripts/selftest.py --base-url http://localhost:8080</code></p></section>
</main>
<script>
async function loadLayers(){
 const r=await fetch('/api/v1/layers'); const j=await r.json();
 const tb=document.getElementById('layers');
 if(!j.ok||!j.layers.length){tb.innerHTML='<tr><td colspan=6 class="muted">暂无图层</td></tr>';return;}
 tb.innerHTML=j.layers.map(l=>`<tr><td><code>${l.layer_id}</code></td><td>${l.name||''}</td>
 <td>v${l.version}</td><td>${l.record_count}</td><td>${l.code_field}</td>
 <td><a href="/api/v1/layers/${l.layer_id}/download">下载 zip</a></td></tr>`).join('');
}
document.getElementById('imp').addEventListener('submit',async e=>{
 e.preventDefault(); const out=document.getElementById('impout'); out.className='muted'; out.textContent='上传校验中…';
 const fd=new FormData(); const shp=e.target.shp.files[0],shx=e.target.shx.files[0],dbf=e.target.dbf.files[0];
 if(shp&&shx&&dbf){fd.append('shp',shp);fd.append('shx',shx);fd.append('dbf',dbf);}
 const r=await fetch('/api/v1/layers/import',{method:'POST',body:fd});
 const j=await r.json();
 out.textContent=JSON.stringify(j,null,2); out.className=r.ok?'ok':'err';
 if(r.ok) loadLayers();
});
loadLayers();
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ParcelLayerAPI/1.0"

    # ---- quiet logging -------------------------------------------------
    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        if os.environ.get("PARCEL_ACCESS_LOG") == "1":
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    # ---- helpers -------------------------------------------------------
    def _send_json(self, obj: dict, status: int = 200, extra_headers: dict | None = None) -> None:
        body = json.dumps(obj, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, str(v))
        self.end_headers()
        self.wfile.write(body)

    def _send_error(self, err: ApiError) -> None:
        try:
            self._send_json(err.to_payload(), err.status)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _read_json(self) -> bytes:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            raise ApiError(400, "EMPTY_BODY", "请求体为空，需要 JSON")
        if length > MAX_JSON_BYTES:
            raise ApiError(413, "BODY_TOO_LARGE", f"JSON 请求体超过 {MAX_JSON_BYTES} 字节限制")
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise ApiError(400, "TRUNCATED_BODY", "请求体读取不完整")
        return raw

    def _expect_continue(self) -> None:
        if "100-continue" in self.headers.get("Expect", "").lower():
            try:
                self.wfile.write(b"HTTP/1.1 100 Continue\r\n\r\n")
                self.wfile.flush()
            except OSError:
                pass

    def _store(self) -> LayerStore:
        return self.server.store  # type: ignore[attr-defined]

    # ---- GET -----------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        try:
            parts, query = self._parse_target()
            if parts == ["health"]:
                return self._send_json({
                    "ok": True, "status": "ok",
                    "service": "parcel-layer-api", "version": "1.0.0",
                    "time": _now_iso(),
                })
            if not parts or parts == [""] or parts == ["index.html"]:
                return self._send_html(INDEX_HTML)
            if parts == ["api", "v1"]:
                return self._send_json(self._api_index())
            if parts == ["api", "v1", "layers"] or parts == ["layers"] or parts == ["api", "layers"]:
                return self._send_json({"ok": True, "layers": self._store().list_layers()})
            if len(parts) >= 4 and parts[0] == "api" and parts[1] == "v1" and parts[2] == "layers":
                lid = parts[3]
                if len(parts) == 4:
                    return self._get_layer(lid)
                if len(parts) == 5 and parts[4] == "schema":
                    return self._get_schema(lid)
                if len(parts) == 5 and parts[4] == "features":
                    return self._list_features(lid, query)
                if len(parts) == 6 and parts[4] == "features":
                    return self._get_feature(lid, parts[5])
                if len(parts) == 6 and parts[4] == "orders":
                    return self._get_order(lid, parts[5])
                if len(parts) == 5 and parts[4] in ("download", "export", "zip", "download.zip"):
                    return self._download(lid)
            self._send_error(ApiError(404, "NOT_FOUND", f"路径 {self.path} 不存在"))
        except ApiError as exc:
            self._send_error(exc)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception as exc:  # pragma: no cover - defensive
            traceback.print_exc()
            self._send_error(ApiError(500, "INTERNAL_ERROR", f"服务器内部错误: {exc}"))

    def do_PUT(self) -> None:  # noqa: N802
        try:
            parts, _ = self._parse_target()
            if (len(parts) == 6 and parts[:3] == ["api", "v1", "layers"]
                    and parts[4] == "features"):
                lid, code = parts[3], parts[5]
                raw = self._read_json()
                body = json.loads(raw.decode("utf-8"), parse_float=Decimal)
                order_no = body.get("order_no") or self._order_header()
                ops = [{
                    "op": "upsert",
                    "parcel_code": body.get("parcel_code") or code,
                    "geometry": body.get("geometry"),
                    "attributes": body.get("attributes") or body.get("properties") or {},
                }]
                result = self._store().commit_batch(lid, order_no, raw, ops)
                return self._send_batch_result(result)
            self._send_error(ApiError(404, "NOT_FOUND", f"路径 {self.path} 不存在"))
        except ApiError as exc:
            self._send_error(exc)
        except json.JSONDecodeError as exc:
            self._send_error(ApiError(400, "BAD_JSON", f"JSON 解析失败: {exc}"))
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception as exc:  # pragma: no cover
            traceback.print_exc()
            self._send_error(ApiError(500, "INTERNAL_ERROR", f"服务器内部错误: {exc}"))

    # ---- POST ----------------------------------------------------------
    def do_POST(self) -> None:  # noqa: N802
        try:
            parts, _ = self._parse_target()
            if parts in (["api", "v1", "layers", "import"], ["import"], ["api", "import"]):
                return self._handle_import()
            if len(parts) == 5 and parts[:3] == ["api", "v1", "layers"] and parts[4] in ("batches", "edit"):
                return self._handle_batch(parts[3])
            if len(parts) == 5 and parts[:3] == ["api", "v1", "layers"] and parts[4] == "features":
                return self._handle_single_feature_post(parts[3])
            self._send_error(ApiError(404, "NOT_FOUND", f"路径 {self.path} 不存在"))
        except ApiError as exc:
            self._send_error(exc)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception as exc:  # pragma: no cover
            traceback.print_exc()
            self._send_error(ApiError(500, "INTERNAL_ERROR", f"服务器内部错误: {exc}"))

    # ---- route handlers ------------------------------------------------
    def _parse_target(self) -> tuple[list[str], dict[str, list[str]]]:
        u = urlsplit(self.path)
        parts = [unquote(p) for p in u.path.split("/") if p]
        return parts, parse_qs(u.query)

    def _send_html(self, html: str, status: int = 200) -> None:
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _api_index(self) -> dict:
        return {
            "ok": True,
            "service": "parcel-layer-api",
            "endpoints": {
                "health": "GET /health",
                "import": "POST /api/v1/layers/import (multipart: shp,shx,dbf or zip)",
                "layers": "GET /api/v1/layers",
                "layer": "GET /api/v1/layers/{layer_id}",
                "schema": "GET /api/v1/layers/{layer_id}/schema",
                "features": "GET /api/v1/layers/{layer_id}/features?code=&limit=&offset=",
                "feature": "GET /api/v1/layers/{layer_id}/features/{code}",
                "batch": "POST /api/v1/layers/{layer_id}/batches",
                "order": "GET /api/v1/layers/{layer_id}/orders/{order_no}",
                "download": "GET /api/v1/layers/{layer_id}/download",
            },
            "batch_request": {
                "order_no": "层内唯一单号；同号同内容重交返回原版本号，内容变化 409",
                "operations": [
                    {
                        "op": "upsert",
                        "parcel_code": "DK001",
                        "geometry": {"type": "Polygon",
                                     "coordinates": [[[500000.0, 3400000.0],
                                                      [500080.0, 3400000.0],
                                                      [500080.0, 3400060.0],
                                                      [500000.0, 3400060.0],
                                                      [500000.0, 3400000.0]]]},
                        "attributes": {"地块名称": "示例地块", "面积": 4800.0},
                    },
                    {"op": "delete", "parcel_code": "DK002"},
                ],
            },
        }

    def _get_layer(self, lid: str) -> None:
        self._send_json({"ok": True, "layer": self._store().layer_summary(lid)})

    def _get_schema(self, lid: str) -> None:
        summary = self._store().layer_summary(lid)
        self._send_json({"ok": True, "layer_id": lid,
                         "code_field": summary["code_field"], "fields": summary["fields"]})

    def _get_feature(self, lid: str, code: str) -> None:
        feature = self._store().get_feature(lid, code)
        if feature is None:
            raise ApiError(404, "PARCEL_NOT_FOUND", f"地块编码 {code!r} 不存在或已删除")
        self._send_json({"ok": True, "feature": feature})

    def _list_features(self, lid: str, query: dict[str, list[str]]) -> None:
        code = (query.get("code", [None])[0])
        if code is not None and code != "":
            return self._get_feature(lid, code)
        try:
            limit = int(query.get("limit", ["500"])[0])
            offset = int(query.get("offset", ["0"])[0])
        except ValueError:
            raise ApiError(400, "BAD_QUERY", "limit/offset 必须是整数")
        limit = max(1, min(limit, 5000))
        offset = max(0, offset)
        total, features = self._store().list_features(lid, limit, offset)
        self._send_json({
            "ok": True, "layer_id": lid, "total": total, "limit": limit, "offset": offset,
            "type": "FeatureCollection", "features": features,
        })

    def _get_order(self, lid: str, order_no: str) -> None:
        order = self._store().get_order(lid, order_no)
        if order is None:
            raise ApiError(404, "ORDER_NOT_FOUND", f"单号 {order_no!r} 没有已回执批次")
        self._send_json({"ok": True, "batch": order})

    def _order_header(self) -> str | None:
        for h in ("X-Order-No", "X-Order-Id", "Idempotency-Key"):
            v = self.headers.get(h)
            if v:
                return v.strip()
        return None

    def _send_batch_result(self, result: dict) -> None:
        self._send_json({"ok": True, "batch": result}, 200)

    def _handle_batch(self, lid: str) -> None:
        raw = self._read_json()
        try:
            body = json.loads(raw.decode("utf-8"), parse_float=Decimal)
        except json.JSONDecodeError as exc:
            raise ApiError(400, "BAD_JSON", f"JSON 解析失败: {exc}") from exc
        if not isinstance(body, dict):
            raise ApiError(400, "BAD_JSON", "批次请求体必须是 JSON 对象")
        order_no = body.get("order_no") or self._order_header()
        ops = body.get("operations")
        result = self._store().commit_batch(lid, order_no, raw, ops)
        self._send_batch_result(result)

    def _handle_single_feature_post(self, lid: str) -> None:
        raw = self._read_json()
        try:
            body = json.loads(raw.decode("utf-8"), parse_float=Decimal)
        except json.JSONDecodeError as exc:
            raise ApiError(400, "BAD_JSON", f"JSON 解析失败: {exc}") from exc
        code = body.get("parcel_code") or (body.get("properties") or {}).get(sf.CODE_FIELD)
        order_no = body.get("order_no") or self._order_header()
        ops = [{
            "op": "upsert",
            "parcel_code": code,
            "geometry": body.get("geometry"),
            "attributes": body.get("attributes") or body.get("properties") or {},
        }]
        result = self._store().commit_batch(lid, order_no, raw, ops)
        self._send_batch_result(result)

    def _handle_import(self) -> None:
        ctype = self.headers.get("Content-Type", "")
        self._expect_continue()
        staging = self._store().tmp_dir / f"import-{uuid.uuid4().hex[:12]}"
        staging.mkdir(parents=True)
        try:
            if ctype.startswith("multipart/form-data"):
                parts = parse_multipart(self.rfile, ctype, staging)
                paths, names = collect_trio(staging, parts)
                requested = None
                for p in parts:
                    if p.name in ("name", "layer_name") and p.filename is None:
                        try:
                            requested = p.path.read_text(encoding="utf-8").strip()
                        except OSError:
                            requested = None
                summary = self._store().import_trio(staging, paths, names, requested)
            elif ctype.startswith("application/zip") or ctype.startswith("application/octet-stream"):
                zip_path = staging / "upload.zip"
                length = int(self.headers.get("Content-Length", "0") or 0)
                stream_raw_to_file(self.rfile, zip_path, MAX_JSON_BYTES * 8, length)
                paths, names = collect_trio(staging, None)
                summary = self._store().import_trio(staging, paths, names, None)
            else:
                raise ApiError(
                    415, "UNSUPPORTED_MEDIA_TYPE",
                    "导入请使用 multipart/form-data（shp/shx/dbf 三个字段或一个 zip 字段）"
                    "或 application/zip 原始上传",
                )
            self._send_json({"ok": True, "layer": summary}, 201)
        finally:
            # import_trio moves the validated files out; remove staging remnants.
            import shutil
            shutil.rmtree(staging, ignore_errors=True)

    # ---- streaming download --------------------------------------------
    def _download(self, lid: str) -> None:
        store = self._store()
        conn = store.open_snapshot(lid)
        headers_sent = False
        try:
            # Pin the version and run every pre-stream check (bad parcel
            # codes, empty layer) *before* sending headers, so a problem
            # answers 409/400 normally instead of dying after a 200.
            meta = store._load_meta(conn)
            version = int(meta["version"])
            store.audit_export_codes(conn, meta)
            plan = store.plan_export(conn, meta, spool_shx=False)
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header(
                "Content-Disposition",
                f'attachment; filename="parcel-layer-v{version}.zip"',
            )
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("X-Layer-Id", lid)
            self.send_header("X-Layer-Version", str(version))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            headers_sent = True
            sink = ChunkedSink(self.wfile)
            zw = StreamingZip(sink)
            # Reuses the pinned snapshot; the audit above already guaranteed
            # every code/attribute is representable, so this cannot fail on
            # encoding after headers have gone out.
            store.stream_zip(lid, conn, zw, pre_planned=plan)
            zw.finish()
            sink.finish()
            self.close_connection = True  # one streamed response per connection
        except ApiError as exc:
            if not headers_sent:
                self._send_error(exc)
            else:
                traceback.print_exc()
                self.close_connection = True
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception as exc:  # pragma: no cover
            traceback.print_exc()
            self.close_connection = True
        finally:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            conn.close()


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def build_server(data_dir: Path, host: str, port: int) -> ThreadingHTTPServer:
    store = LayerStore(data_dir)

    class _Server(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    httpd = _Server((host, port), Handler)
    httpd.store = store  # type: ignore[attr-defined]
    return httpd


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Parcel Shapefile layer editing API")
    parser.add_argument("--host", default=os.environ.get("PARCEL_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PARCEL_PORT", "8080")))
    parser.add_argument(
        "--data-dir",
        default=os.environ.get(
            "PARCEL_DATA_DIR", str(Path(__file__).resolve().parent.parent / "data")
        ),
    )
    args = parser.parse_args(argv)
    data_dir = Path(args.data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    httpd = build_server(data_dir, args.host, args.port)
    print(f"[parcel-api] data dir : {data_dir}", flush=True)
    print(f"[parcel-api] listening: http://{args.host}:{args.port}", flush=True)
    try:
        httpd.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        print("\n[parcel-api] shutting down", flush=True)
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
