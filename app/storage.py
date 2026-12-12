"""Persistent layer storage.

Design goals mapped to the task constraints:

* Imported trio files are stored byte-for-byte under ``base/`` (the immutable
  baseline, total size ``S``).
* Every committed batch is one SQLite transaction touching the order ledger,
  the per-parcel overlay table and the monotonic version counter.  A batch is
  therefore all-or-nothing even across ``SIGKILL``/restart; an order number is
  the idempotency key.
* Overlay rows hold the *latest full state* of a changed parcel, so editing
  one parcel writes pages proportional to that parcel -- never to layer size.
* Downloads run against a pinned SQLite WAL read snapshot and stream the three
  rebuilt files; only an ``8*N``-byte SHX staging file touches disk, and only
  one record at a time is buffered in memory.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

try:  # support both ``python -m app.server`` and ``python app/server.py``
    from . import shapefile as sf
    from .errors import ApiError, OrderConflict
except ImportError:  # pragma: no cover
    import shapefile as sf
    from errors import ApiError, OrderConflict

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS base_codes (
    code TEXT PRIMARY KEY,
    ord INTEGER NOT NULL,
    dbf_offset INTEGER NOT NULL,
    rec_length INTEGER NOT NULL,
    shp_header_offset INTEGER NOT NULL,
    shp_content_length INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS parcels (
    code TEXT PRIMARY KEY,
    deleted INTEGER NOT NULL DEFAULT 0,
    geom BLOB,
    attrs TEXT,
    created_seq INTEGER NOT NULL,
    batch_seq INTEGER NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
    order_no TEXT PRIMARY KEY,
    seq INTEGER NOT NULL,
    version INTEGER NOT NULL,
    req_hash TEXT NOT NULL,
    summary TEXT NOT NULL,
    created_at REAL NOT NULL
);
"""


class LayerStore:
    def __init__(self, data_dir: str | Path):
        self.data_dir = Path(data_dir)
        self.layers_dir = self.data_dir / "layers"
        self.tmp_dir = self.data_dir / "tmp"
        self.layers_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ paths

    def layer_dir(self, layer_id: str) -> Path:
        if not layer_id or "/" in layer_id or ".." in layer_id:
            raise ApiError(404, "LAYER_NOT_FOUND", f"图层 {layer_id!r} 不存在")
        d = self.layers_dir / layer_id
        if not d.is_dir() or not (d / "state.db").exists():
            raise ApiError(404, "LAYER_NOT_FOUND", f"图层 {layer_id!r} 不存在")
        return d

    def db_path(self, layer_id: str) -> Path:
        return self.layer_dir(layer_id) / "state.db"

    def connect(self, layer_id: str, snapshot: bool = False) -> sqlite3.Connection:
        conn = sqlite3.connect(
            f"file:{self.db_path(layer_id)}?mode=rwc",
            uri=True,
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA synchronous=FULL")
        if not snapshot:
            conn.execute("PRAGMA journal_mode=WAL")
        return conn

    # ------------------------------------------------------------------ import

    def import_trio(
        self,
        staging_dir: str | Path,
        paths: dict[str, Path],
        names: dict[str, str],
        requested_name: str | None = None,
    ) -> dict[str, Any]:
        """Validate a staged trio and persist it as a new layer.

        ``paths`` maps 'shp'/'shx'/'dbf' to files already on disk.  On any
        validation error the whole import is rejected and no layer is created.
        """
        staging_dir = Path(staging_dir)
        missing = [ext for ext in ("shp", "shx", "dbf") if ext not in paths or not paths[ext].exists()]
        if missing:
            raise ApiError(
                400,
                "IMPORT_INCOMPLETE",
                "三件套不完整，必须同时提供 .shp、.shx、.dbf",
                [{"file": f"*.{ext}", "reason": "缺少该文件", "offset": None} for ext in missing],
            )

        # 1) Full validation against the staged bytes -- nothing is committed yet.
        try:
            validated = sf.validate_trio(
                paths["shp"], paths["shx"], paths["dbf"], names=names
            )
        except sf.ShapeValidationError as exc:
            raise ApiError(
                400,
                "IMPORT_REJECTED",
                "三件套校验失败，整份拒收（未创建任何图层）",
                [exc.detail()],
            ) from exc

        layer_id = "L" + uuid.uuid4().hex[:12]
        ldir = self.layers_dir / layer_id
        base_dir = ldir / "base"
        export_tmp = ldir / "tmp"
        base_dir.mkdir(parents=True)
        export_tmp.mkdir()
        try:
            # 2) Move the validated originals into the immutable baseline.
            canonical = {
                "shp": base_dir / "current.shp",
                "shx": base_dir / "current.shx",
                "dbf": base_dir / "current.dbf",
            }
            for ext in ("shp", "shx", "dbf"):
                src = paths[ext]
                dst = canonical[ext]
                shutil.move(str(src), str(dst))

            stem = self._safe_stem(requested_name or names.get("shp") or "parcels")
            now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
            meta = {
                "layer_id": layer_id,
                "name": stem,
                "export_stem": stem,
                "code_field": validated.code_field,
                "encoding": validated.encoding,
                "fields_json": json.dumps(
                    [{"name": f.name, "ftype": f.ftype, "length": f.length,
                      "decimals": f.decimals} for f in validated.fields],
                    ensure_ascii=False,
                ),
                "version": "1",
                "batch_seq": "0",
                "record_count": str(len(validated.records)),
                "bbox_json": json.dumps(list(validated.bbox)),
                "created_at": now_iso,
                "base_names_json": json.dumps(validated.names, ensure_ascii=False),
                "base_sizes_json": json.dumps(validated.sizes),
                "base_total": str(sum(validated.sizes.values())),
            }

            conn = sqlite3.connect(ldir / "state.db", isolation_level=None)
            try:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=FULL")
                conn.executescript(SCHEMA)
                conn.execute("BEGIN")
                try:
                    conn.executemany(
                        "INSERT INTO meta(key,value) VALUES(?,?)",
                        list(meta.items()),
                    )
                    conn.executemany(
                        """INSERT INTO base_codes
                           (code,ord,dbf_offset,rec_length,shp_header_offset,shp_content_length)
                           VALUES(?,?,?,?,?,?)""",
                        [
                            (r.code, r.ordinal, r.dbf_offset, r.rec_length,
                             r.shp_header_offset, r.shp_content_length)
                            for r in validated.records
                        ],
                    )
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
            finally:
                conn.close()
        except Exception:
            shutil.rmtree(ldir, ignore_errors=True)
            raise

        return self.layer_summary(layer_id)

    @staticmethod
    def _safe_stem(name: str) -> str:
        stem = Path(name).stem or "parcels"
        cleaned = "".join(ch for ch in stem if ch.isalnum() or ch in "._-一-鿿")
        return cleaned[:64] or "parcels"

    # ------------------------------------------------------------------ reads

    def _load_meta(self, conn: sqlite3.Connection) -> dict[str, Any]:
        rows = conn.execute("SELECT key,value FROM meta").fetchall()
        meta = {r["key"]: r["value"] for r in rows}
        meta["fields"] = [sf.Field(**f) for f in json.loads(meta["fields_json"])]
        meta["bbox"] = tuple(json.loads(meta["bbox_json"]))
        meta["base_names"] = json.loads(meta["base_names_json"])
        meta["base_sizes"] = json.loads(meta["base_sizes_json"])
        return meta

    def list_layers(self) -> list[dict[str, Any]]:
        out = []
        if not self.layers_dir.exists():
            return out
        for db in sorted(self.layers_dir.glob("*/state.db")):
            lid = db.parent.name
            try:
                conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
                conn.row_factory = sqlite3.Row
                meta = {r["key"]: r["value"] for r in conn.execute("SELECT key,value FROM meta")}
                conn.close()
                out.append({
                    "layer_id": lid,
                    "name": meta.get("name"),
                    "code_field": meta.get("code_field"),
                    "version": int(meta.get("version", "1")),
                    "record_count": int(meta.get("record_count", "0")),
                    "created_at": meta.get("created_at"),
                })
            except sqlite3.Error:
                continue
        return out

    def layer_summary(self, layer_id: str) -> dict[str, Any]:
        conn = self.connect(layer_id)
        try:
            meta = self._load_meta(conn)
            count, bbox = self._count_and_bbox(conn, meta)
            return {
                "layer_id": layer_id,
                "name": meta["name"],
                "code_field": meta["code_field"],
                "encoding": meta["encoding"],
                "version": int(meta["version"]),
                "batch_seq": int(meta["batch_seq"]),
                "record_count": count,
                "bbox": list(bbox),
                "fields": [
                    {"name": f.name, "type": f.ftype, "length": f.length, "decimals": f.decimals}
                    for f in meta["fields"]
                ],
                "files": {
                    ext: {"name": meta["base_names"].get(ext), "size": meta["base_sizes"].get(ext)}
                    for ext in ("shp", "shx", "dbf")
                },
                "base_total_bytes": int(meta["base_total"]),
                "created_at": meta["created_at"],
            }
        finally:
            conn.close()

    def _count_and_bbox(
        self, conn: sqlite3.Connection, meta: dict[str, Any]
    ) -> tuple[int, tuple[float, float, float, float]]:
        count = 0
        bbox = [math_inf(), math_inf(), -math_inf(), -math_inf()]
        for item in self._emitted_items(conn, meta):
            count += 1
            b = sf.content_bbox(item["content"])
            for i in range(4):
                bbox[i] = min(bbox[i], b[i]) if i < 2 else max(bbox[i], b[i])
        return count, (bbox[0], bbox[1], bbox[2], bbox[3])

    # ------------------------------------------------------------- batch write

    def commit_batch(
        self, layer_id: str, order_no: str | None, raw_body: bytes, ops: Any
    ) -> dict[str, Any]:
        order_no = (order_no or "").strip()
        if not order_no:
            raise ApiError(
                400, "MISSING_ORDER_NO",
                "写请求必须携带单号 order_no（同号重交用于幂等，内容变化返回 409）",
            )
        if len(order_no) > 128:
            raise ApiError(400, "INVALID_ORDER_NO", "单号长度不能超过 128 字符")
        if not isinstance(ops, list) or not ops:
            raise ApiError(400, "EMPTY_BATCH", "批次 operations 必须是非空数组")

        req_hash = hashlib.sha256(raw_body or b"").hexdigest()
        conn = self.connect(layer_id)
        try:
            # Serialise writers per layer and validate against the same snapshot
            # that the commit will use.
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT version,req_hash,summary FROM orders WHERE order_no=?", (order_no,)
            ).fetchone()
            if existing is not None:
                conn.rollback()
                if existing["req_hash"] == req_hash:
                    return {
                        "replayed": True,
                        "order_no": order_no,
                        "version": int(existing["version"]),
                        "summary": json.loads(existing["summary"]),
                    }
                raise OrderConflict(order_no, int(existing["version"]))

            meta = self._load_meta(conn)
            prepared = self._prepare_ops(conn, meta, ops)

            seq = int(meta["batch_seq"]) + 1
            version = int(meta["version"]) + 1
            now = time.time()

            for u in prepared["upserts"]:
                conn.execute(
                    """INSERT INTO parcels
                       (code,deleted,geom,attrs,created_seq,batch_seq,updated_at)
                       VALUES (?,0,?,?,?,?,?)
                       ON CONFLICT(code) DO UPDATE SET
                         deleted=0, geom=excluded.geom, attrs=excluded.attrs,
                         batch_seq=excluded.batch_seq, updated_at=excluded.updated_at""",
                    (u["code"], u["geom"], json.dumps(u["attrs"], ensure_ascii=False),
                     u["created_seq"], seq, now),
                )
            for code in prepared["deletes"]:
                conn.execute(
                    """INSERT INTO parcels
                       (code,deleted,geom,attrs,created_seq,batch_seq,updated_at)
                       VALUES (?,1,NULL,NULL,?,?,?)
                       ON CONFLICT(code) DO UPDATE SET
                         deleted=1, geom=NULL, attrs=NULL,
                         batch_seq=excluded.batch_seq, updated_at=excluded.updated_at""",
                    (code, seq, seq, now),
                )

            summary = {
                "upserted": len(prepared["upserts"]),
                "deleted": len(prepared["deletes"]),
                "codes": [u["code"] for u in prepared["upserts"]] + list(prepared["deletes"]),
            }
            conn.execute(
                "INSERT INTO orders(order_no,seq,version,req_hash,summary,created_at) "
                "VALUES (?,?,?,?,?,?)",
                (order_no, seq, version, req_hash,
                 json.dumps(summary, ensure_ascii=False), now),
            )
            new_count = self._sql_count(conn)
            conn.execute("UPDATE meta SET value=? WHERE key='version'", (str(version),))
            conn.execute("UPDATE meta SET value=? WHERE key='batch_seq'", (str(seq),))
            conn.execute("UPDATE meta SET value=? WHERE key='record_count'", (str(new_count),))
            conn.commit()
            return {
                "replayed": False,
                "order_no": order_no,
                "seq": seq,
                "version": version,
                "summary": summary,
            }
        except ApiError:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            raise
        except sf.GeometryError as exc:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            raise ApiError(
                400, "BATCH_INVALID", f"批次几何校验失败：{exc}", [exc.detail()]
            ) from exc
        except sqlite3.Error as exc:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            raise ApiError(500, "STORAGE_ERROR", f"批次提交失败：{exc}") from exc
        finally:
            conn.close()

    def get_order(self, layer_id: str, order_no: str) -> dict[str, Any] | None:
        conn = self.connect(layer_id)
        try:
            row = conn.execute(
                "SELECT order_no,seq,version,summary,created_at FROM orders WHERE order_no=?",
                (order_no,),
            ).fetchone()
            if row is None:
                return None
            return {
                "order_no": row["order_no"],
                "seq": row["seq"],
                "version": row["version"],
                "summary": json.loads(row["summary"]),
                "created_at": datetime.fromtimestamp(row["created_at"], timezone.utc).isoformat(),
            }
        finally:
            conn.close()

    def _sql_count(self, conn: sqlite3.Connection) -> int:
        row = conn.execute(
            """SELECT
                 (SELECT COUNT(*) FROM base_codes b
                    WHERE NOT EXISTS (SELECT 1 FROM parcels p
                                      WHERE p.code=b.code AND p.deleted=1))
                 + (SELECT COUNT(*) FROM parcels p
                     WHERE p.deleted=0
                       AND p.code NOT IN (SELECT code FROM base_codes)) AS cnt"""
        ).fetchone()
        return int(row["cnt"])

    # ------------------------------------------------------------- validation

    def _prepare_ops(
        self, conn: sqlite3.Connection, meta: dict[str, Any], ops: list[Any]
    ) -> dict[str, list[dict[str, Any]]]:
        fields: list[sf.Field] = meta["fields"]
        field_map = {f.name: f for f in fields}
        code_field = meta["code_field"]
        encoding = meta["encoding"]

        # Collapse the batch to one final effect per code (last op wins).
        changes: dict[str, dict[str, Any]] = {}
        first_index: dict[str, int] = {}
        for i, op in enumerate(ops):
            if not isinstance(op, dict):
                raise ApiError(400, "BATCH_INVALID", f"第 {i + 1} 个操作不是对象",
                               [{"op_index": i, "reason": "operation must be an object"}])
            kind = str(op.get("op") or op.get("action") or "").strip().lower()
            is_feature = op.get("type") == "Feature"
            if not kind and is_feature:
                kind = "upsert"
            if kind in ("delete", "remove", "del"):
                code = self._resolve_code(op, code_field, op.get("parcel_code") or op.get("code")
                                           or op.get("id"))
                changes[code] = {"kind": "delete", "op_index": i}
                first_index.setdefault(code, i)
                continue
            if kind in ("upsert", "add", "create", "update", "put", "save", "modify", ""):
                feature = op.get("feature") if isinstance(op.get("feature"), dict) else None
                props = op.get("attributes")
                if props is None and feature is not None:
                    props = feature.get("properties")
                if props is None:
                    props = op.get("properties")
                if props is None:
                    props = {}
                if not isinstance(props, dict):
                    raise ApiError(400, "BATCH_INVALID",
                                   f"第 {i + 1} 个操作的 attributes/properties 必须是对象",
                                   [{"op_index": i, "path": "attributes"}])
                code = (op.get("parcel_code") or op.get("code") or op.get("id")
                        or props.get(code_field)
                        or (feature.get("properties", {}).get(code_field) if feature else None))
                code = self._resolve_code(op, code_field, code, i)
                geom_raw = op.get("geometry")
                if geom_raw is None and feature is not None:
                    geom_raw = feature.get("geometry")
                if code not in changes:
                    changes[code] = {"kind": "upsert", "patches": [], "geom": None,
                                     "op_index": i}
                    first_index[code] = i
                ch = changes[code]
                if ch["kind"] == "delete":
                    ch = {"kind": "upsert", "patches": [], "geom": None, "op_index": i}
                    changes[code] = ch
                ch["patches"].append((i, props))
                if geom_raw is not None:
                    ch["geom"] = geom_raw
            else:
                raise ApiError(
                    400, "BATCH_INVALID",
                    f"第 {i + 1} 个操作的 op={kind!r} 非法，应为 upsert 或 delete",
                    [{"op_index": i, "op": kind}],
                )

        upserts: list[dict[str, Any]] = []
        deletes: list[str] = []
        ldir = self.layer_dir(meta["layer_id"])
        base_shp = ldir / "base" / "current.shp"
        base_dbf = ldir / "base" / "current.dbf"

        # Every code touched by this batch must fit its DBF C field byte width
        # and read back identically once written.  A failure here aborts the
        # whole batch before any state change, so the order number is never
        # consumed and remains reusable.
        code_field_obj = field_map[code_field]
        for code, ch in changes.items():
            try:
                sf.check_code_roundtrip(code, code_field_obj, encoding)
            except sf.GeometryError as exc:
                raise ApiError(
                    400, "BATCH_INVALID",
                    f"地块编码校验失败，整批拒收：{exc}",
                    [{"op_index": ch["op_index"], "code": code,
                      "field": code_field, "max_bytes": code_field_obj.length,
                      "reason": "PARCEL_CODE_NOT_ROUNDTRIPPABLE"}],
                ) from exc

        for code, ch in changes.items():
            parcel_row = conn.execute(
                "SELECT deleted,geom,attrs,created_seq FROM parcels WHERE code=?", (code,)
            ).fetchone()
            base_row = conn.execute(
                "SELECT * FROM base_codes WHERE code=?", (code,)
            ).fetchone()
            active = bool(parcel_row is not None and parcel_row["deleted"] == 0) or (
                parcel_row is None and base_row is not None
            )

            if ch["kind"] == "delete":
                if not active:
                    raise ApiError(
                        400, "BATCH_INVALID",
                        f"批次试图删除不存在或已删除的地块 {code!r}，整批不生效",
                        [{"op_index": ch["op_index"], "code": code,
                          "reason": "PARCEL_NOT_FOUND"}],
                    )
                deletes.append(code)
                continue

            # ---- upsert: build the merged full attribute map -------------
            if parcel_row is not None and parcel_row["deleted"] == 0:
                attrs = json.loads(parcel_row["attrs"])
                current_geom = parcel_row["geom"]
                created_seq = int(parcel_row["created_seq"])
            elif base_row is not None:
                with open(base_dbf, "rb") as f:
                    f.seek(base_row["dbf_offset"])
                    rec = f.read(base_row["rec_length"])
                attrs = sf.decode_dbf_record(rec, fields, encoding)
                with open(base_shp, "rb") as f:
                    f.seek(base_row["shp_header_offset"] + 8)
                    current_geom = f.read(base_row["shp_content_length"])
                created_seq = int(meta["batch_seq"])  # first overlay update
            else:
                attrs = {f.name: "" for f in fields}
                current_geom = None
                created_seq = int(meta["batch_seq"]) + 1

            for op_index, patch in ch["patches"]:
                for key, value in patch.items():
                    if key == code_field:
                        continue
                    fobj = field_map.get(key)
                    if fobj is None:
                        raise ApiError(
                            400, "UNKNOWN_ATTRIBUTE_FIELD",
                            f"属性字段 {key!r} 不存在于图层 schema；本图层字段为："
                            + "、".join(f"{f.name}({f.ftype}{f.length})" for f in fields),
                            [{"op_index": op_index, "field": key,
                              "allowed_fields": [f.name for f in fields]}],
                        )
                    normalized = self._normalize_attr_value(value, fobj, encoding, op_index, key)
                    attrs[key] = normalized
            attrs[code_field] = code

            # ---- geometry: replace when supplied, otherwise retain -------
            if ch["geom"] is not None:
                rings = sf.normalize_polygon(ch["geom"], ch["op_index"])
                geom_content = sf.polygon_content(rings)
            elif current_geom is not None:
                geom_content = current_geom
            else:
                raise ApiError(
                    400, "NEW_PARCEL_REQUIRES_GEOMETRY",
                    f"新增地块 {code!r} 必须提供 Polygon geometry",
                    [{"op_index": ch["op_index"], "code": code}],
                )
            # Touch the bbox parser to guarantee the stored blob is type 5.
            sf.content_bbox(geom_content)
            upserts.append({
                "code": code, "geom": geom_content, "attrs": attrs,
                "created_seq": created_seq,
            })

        return {"upserts": upserts, "deletes": deletes}

    @staticmethod
    def _resolve_code(op: dict, code_field: str, code: Any, op_index: int | None = None) -> str:
        if code is None or (isinstance(code, str) and not code.strip()):
            raise ApiError(
                400, "MISSING_PARCEL_CODE",
                f"操作缺少唯一键 {code_field!r}（可用 parcel_code 或 attributes[{code_field!r}]）",
                [{"op_index": op_index, "reason": f"missing {code_field}"}],
            )
        if isinstance(code, float):
            code = str(int(code)) if code.is_integer() else str(code)
        else:
            code = str(code).strip()
        if not code:
            raise ApiError(400, "MISSING_PARCEL_CODE", f"地块编码不能为空",
                           [{"op_index": op_index}])
        if len(code) > 254:
            raise ApiError(400, "INVALID_PARCEL_CODE", "地块编码长度不能超过 254",
                           [{"op_index": op_index, "code": code[:32]}])
        return code

    @staticmethod
    def _normalize_attr_value(value: Any, fobj: sf.Field, encoding: str,
                              op_index: int, key: str) -> str:
        from decimal import Decimal, InvalidOperation

        if value is None:
            return ""
        if isinstance(value, bool):
            text = "1" if value else "0"
        elif isinstance(value, Decimal):
            text = format(value, "f")
        elif isinstance(value, float):
            text = repr(value)
        else:
            text = str(value)
        if fobj.ftype == "C":
            # Strict encode: no errors="replace" -- a value that cannot be
            # represented in the layer encoding rejects the batch instead of
            # being silently mangled in the exported DBF.
            try:
                raw = text.encode(encoding)
            except UnicodeEncodeError as exc:
                raise ApiError(
                    400, "INVALID_ATTRIBUTE_VALUE",
                    f"字符字段 {key!r} 的值含 {encoding} 无法表示的字符（位置 {exc.start}），整批拒收",
                    [{"op_index": op_index, "field": key, "reason": "UNENCODABLE_VALUE"}],
                ) from exc
            if len(raw) > fobj.length:
                raise ApiError(
                    400, "ATTRIBUTE_VALUE_TOO_LONG",
                    f"字符字段 {key!r} 宽度 {fobj.length} 字节，值编码后 {len(raw)} 字节，整批拒收",
                    [{"op_index": op_index, "field": key, "max_bytes": fobj.length,
                      "actual_bytes": len(raw)}],
                )
            try:
                if text != raw.ljust(fobj.length, b" ").rstrip(b" ").decode(encoding):
                    raise ApiError(
                        400, "INVALID_ATTRIBUTE_VALUE",
                        f"字符字段 {key!r} 的值 {text!r} 写入 DBF 后无法原样读回，整批拒收",
                        [{"op_index": op_index, "field": key, "reason": "VALUE_NOT_ROUNDTRIPPABLE"}],
                    )
            except UnicodeDecodeError as exc:
                raise ApiError(
                    400, "INVALID_ATTRIBUTE_VALUE",
                    f"字符字段 {key!r} 的值写入 DBF 后无法按 {encoding} 读回：{exc.reason}",
                    [{"op_index": op_index, "field": key, "reason": "VALUE_NOT_ROUNDTRIPPABLE"}],
                ) from exc
            return text
        # N field
        try:
            dec = Decimal(text)
            if not dec.is_finite():
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            raise ApiError(
                400, "INVALID_NUMERIC_ATTRIBUTE",
                f"数值字段 {key!r} 收到非数字值 {text!r}",
                [{"op_index": op_index, "field": key, "value": text}],
            )
        quant = Decimal(1).scaleb(-fobj.decimals) if fobj.decimals > 0 else Decimal(1)
        try:
            rounded = dec.quantize(quant)
        except Exception:
            raise ApiError(400, "INVALID_NUMERIC_ATTRIBUTE",
                           f"数值字段 {key!r} 精度无法表示 {text!r}",
                           [{"op_index": op_index, "field": key}])
        rendered = f"{rounded:.{fobj.decimals}f}" if fobj.decimals > 0 else f"{rounded:.0f}"
        if len(rendered) > fobj.length:
            raise ApiError(
                400, "NUMERIC_VALUE_OVERFLOW",
                f"数值字段 {key!r} 宽度 {fobj.length}/小数 {fobj.decimals} 位，值 {rendered} 超长",
                [{"op_index": op_index, "field": key, "rendered": rendered,
                  "width": fobj.length, "decimals": fobj.decimals}],
            )
        return text

    # ------------------------------------------------------------- features

    def get_feature(self, layer_id: str, code: str) -> dict[str, Any] | None:
        conn = self.connect(layer_id)
        try:
            meta = self._load_meta(conn)
            row = conn.execute(
                "SELECT deleted,geom,attrs FROM parcels WHERE code=?", (code,)
            ).fetchone()
            base = conn.execute("SELECT * FROM base_codes WHERE code=?", (code,)).fetchone()
            if row is not None and row["deleted"] == 1:
                return None
            if row is not None and row["geom"] is not None:
                rings = sf.polygon_rings_from_content(row["geom"])
                attrs = json.loads(row["attrs"])
            elif base is not None:
                ldir = self.layer_dir(layer_id)
                with open(ldir / "base" / "current.shp", "rb") as f:
                    f.seek(base["shp_header_offset"] + 8)
                    content = f.read(base["shp_content_length"])
                with open(ldir / "base" / "current.dbf", "rb") as f:
                    f.seek(base["dbf_offset"])
                    rec = f.read(base["rec_length"])
                rings = sf.polygon_rings_from_content(content)
                attrs = sf.decode_dbf_record(rec, meta["fields"], meta["encoding"])
            else:
                return None
            return {
                "type": "Feature",
                "layer_id": layer_id,
                "properties": attrs,
                "geometry": {"type": "Polygon", "coordinates": rings},
            }
        finally:
            conn.close()

    def list_features(
        self, layer_id: str, limit: int, offset: int
    ) -> tuple[int, list[dict[str, Any]]]:
        conn = self.connect(layer_id)
        try:
            meta = self._load_meta(conn)
            total = self._sql_count(conn)
            features: list[dict[str, Any]] = []
            skipped = 0
            for item in self._emitted_items(conn, meta):
                if skipped < offset:
                    skipped += 1
                    continue
                if len(features) >= limit:
                    break
                rings = sf.polygon_rings_from_content(item["content"])
                features.append({
                    "type": "Feature",
                    "properties": item["attrs"],
                    "geometry": {"type": "Polygon", "coordinates": rings},
                })
            return total, features
        finally:
            conn.close()

    # ------------------------------------------------------------- export

    def open_snapshot(self, layer_id: str) -> sqlite3.Connection:
        conn = self.connect(layer_id, snapshot=True)
        conn.execute("BEGIN")  # pin a WAL read snapshot for the whole download
        return conn

    def audit_export_codes(self, conn: sqlite3.Connection, meta: dict[str, Any]) -> None:
        """Verify every emitted parcel key can be written and read back.

        Runs on the download's pinned read snapshot *before* any HTTP headers
        are sent and materialises one parcel at a time, so memory stays flat.
        A legacy/bad code (NUL, residual multibyte byte, over-width) makes the
        download fail with 409 naming the offending codes instead of producing
        a zip that cannot be re-imported or dying mid-stream after 200.
        """
        encoding = meta["encoding"]
        code_field = meta["code_field"]
        code_field_obj = next(f for f in meta["fields"] if f.name == code_field)
        bad: list[dict[str, Any]] = []
        for item in self._emitted_items(conn, meta):
            code = item["code"]
            try:
                sf.check_code_roundtrip(code, code_field_obj, encoding)
            except sf.GeometryError as exc:
                bad.append({"code": code, "reason": str(exc)})
        if bad:
            raise ApiError(
                409,
                "EXPORT_REJECTED_BAD_CODE",
                "当前版本存在无法无损写入 DBF 的地块编码，下载已拒绝；"
                "请按编码删除问题地块并换码补录后再下载",
                bad,
            )

    def _emitted_items(
        self, conn: sqlite3.Connection, meta: dict[str, Any]
    ) -> Iterator[dict[str, Any]]:
        """Yield the effective parcels in export order (base order, then adds).

        Deleted base/overlay codes are skipped; overlay rows replace base
        content/attributes.  One parcel is materialised at a time.
        """
        ldir = self.layer_dir(meta["layer_id"])
        fields = meta["fields"]
        encoding = meta["encoding"]
        shp_path = ldir / "base" / "current.shp"
        dbf_path = ldir / "base" / "current.dbf"
        base_rows = conn.execute(
            "SELECT code,dbf_offset,rec_length,shp_header_offset,shp_content_length "
            "FROM base_codes ORDER BY ord"
        ).fetchall()
        with open(shp_path, "rb") as fshp, open(dbf_path, "rb") as fdbf:
            for br in base_rows:
                p = conn.execute(
                    "SELECT deleted,geom,attrs FROM parcels WHERE code=?", (br["code"],)
                ).fetchone()
                if p is not None and p["deleted"] == 1:
                    continue
                if p is not None and p["geom"] is not None:
                    yield {
                        "code": br["code"],
                        "content": bytes(p["geom"]),
                        "attrs": json.loads(p["attrs"]),
                    }
                    continue
                fshp.seek(br["shp_header_offset"] + 8)
                content = fshp.read(br["shp_content_length"])
                fdbf.seek(br["dbf_offset"])
                rec = fdbf.read(br["rec_length"])
                yield {
                    "code": br["code"],
                    "content": content,
                    "attrs": sf.decode_dbf_record(rec, fields, encoding),
                }
        new_rows = conn.execute(
            "SELECT code,geom,attrs FROM parcels "
            "WHERE deleted=0 AND code NOT IN (SELECT code FROM base_codes) "
            "ORDER BY created_seq, code"
        ).fetchall()
        for nr in new_rows:
            yield {
                "code": nr["code"],
                "content": bytes(nr["geom"]),
                "attrs": json.loads(nr["attrs"]),
            }

    def plan_export(
        self, conn: sqlite3.Connection, meta: dict[str, Any], spool_shx: bool = True
    ) -> dict[str, Any]:
        """Streaming planning pass: count, recompute bbox, spool SHX entries."""
        shx_tmp = None
        tmp_f = None
        if spool_shx:
            export_tmp = self.layer_dir(meta["layer_id"]) / "tmp"
            export_tmp.mkdir(exist_ok=True)
            tmp_f = tempfile.NamedTemporaryFile(
                dir=export_tmp, prefix="shx-", suffix=".tmp", delete=False
            )
            shx_tmp = tmp_f.name
            tmp_f.write(b"\x00" * sf.HEADER_SIZE)
        cursor = sf.HEADER_SIZE
        count = 0
        bbox = [math_inf(), math_inf(), -math_inf(), -math_inf()]
        try:
            for item in self._emitted_items(conn, meta):
                content = item["content"]
                clen = len(content)
                if tmp_f is not None:
                    tmp_f.write(sf.shx_entry(cursor, clen))
                b = sf.content_bbox(content)
                bbox[0] = min(bbox[0], b[0])
                bbox[1] = min(bbox[1], b[1])
                bbox[2] = max(bbox[2], b[2])
                bbox[3] = max(bbox[3], b[3])
                cursor += 8 + clen
                count += 1
            if count == 0:
                # An empty layer is not a valid polygon shapefile; the API still
                # allows deleting everything? The spec implies parcels remain;
                # guard with a clear error.
                raise ApiError(409, "LAYER_EMPTY", "当前版本已无任何地块，无法导出有效面要素三件套")
            if tmp_f is not None:
                tmp_f.seek(0)
                tmp_f.write(sf.shx_header((bbox[0], bbox[1], bbox[2], bbox[3]), count))
                tmp_f.flush()
                os.fsync(tmp_f.fileno())
                tmp_f.close()
                tmp_f = None
            return {
                "count": count,
                "bbox": (bbox[0], bbox[1], bbox[2], bbox[3]),
                "shp_length": cursor,
                "shx_tmp": shx_tmp,
            }
        except Exception:
            if tmp_f is not None:
                tmp_f.close()
            if shx_tmp:
                try:
                    os.unlink(shx_tmp)
                except OSError:
                    pass
            raise

    def stream_zip(
        self, layer_id: str, conn: sqlite3.Connection, zw: "StreamingZip",
        pre_planned: dict[str, Any] | None = None,
    ) -> int:
        """Write the version-pinned trio zip members into ``zw``. Returns version.

        ``pre_planned`` is the result of an earlier no-spool planning pass used
        by the HTTP layer to decide on 200 vs 409 before sending headers; the
        SHX spool is still (re)built here because it is stream-local state.
        Both passes stream one parcel at a time.
        """
        meta = self._load_meta(conn)
        version = int(meta["version"])
        # Reject non-roundtrippable parcel keys before emitting a single byte,
        # so the HTTP layer can still answer 409 (no half-sent 200 stream).
        self.audit_export_codes(conn, meta)
        plan = self.plan_export(conn, meta, spool_shx=True)
        if pre_planned is not None:
            # Sanity: the snapshot is pinned, so counts must be identical.
            if pre_planned["count"] != plan["count"]:  # pragma: no cover
                raise ApiError(500, "EXPORT_RACE", "下载快照在规划阶段发生变化")
        shx_tmp = plan["shx_tmp"]
        try:
            stem = meta["export_stem"]
            fields = meta["fields"]
            encoding = meta["encoding"]

            # ---- .shp: fresh headers with continuous record numbers ------
            zw.start_member(f"{stem}.shp")
            zw.write(sf.shp_header(plan["bbox"], plan["shp_length"] // 2))
            recno = 0
            for item in self._emitted_items(conn, meta):
                recno += 1
                content = item["content"]
                zw.write(struct_pack_record_header(recno, len(content)))
                zw.write(content)
            zw.finish_member()

            # ---- .dbf: same continuous order, rebuilt header -------------
            zw.start_member(f"{stem}.dbf")
            zw.write(sf.dbf_header(fields, plan["count"], encoding))
            for item in self._emitted_items(conn, meta):
                zw.write(sf.serialize_dbf_record(fields, item["attrs"], encoding))
            zw.write(bytes([sf.DBF_EOF]))
            zw.finish_member()

            # ---- .shx: streamed from the spooled index -------------------
            zw.start_member(f"{stem}.shx")
            with open(shx_tmp, "rb") as f:
                while True:
                    chunk = f.read(1 << 16)
                    if not chunk:
                        break
                    zw.write(chunk)
            zw.finish_member()
            return version
        finally:
            if shx_tmp:
                try:
                    os.unlink(shx_tmp)
                except OSError:
                    pass


def math_inf() -> float:
    return float("inf")


def struct_pack_record_header(recno: int, content_len: int) -> bytes:
    import struct

    return struct.pack(">iI", recno, content_len // 2)
