# 地块图层编辑 HTTP API（ESRI Shapefile / dBASE III）

面向外业共享盘场景的地块图层服务：严格校验 `.shp / .shx / .dbf` 三件套，
以 **“地块编码”** 为唯一键导入只含面要素（Shape 类型 5）与 dBASE III
字符(C)/数值(N)字段的图层；提供**整批原子**的增/改/删接口，写请求带**单号**
幂等；删除后记录号连续、包围盒重算；支持慢客户端流式下载“开始下载时刻”的
版本 zip；强停/重启后只保留已回执批次且版号续增。纯 Python 标准库实现，
可通过 Docker Compose 一键启动，附带 16 个坏样本与 87 项端到端自检。

---

## 1. 快速开始

### Docker Compose（推荐）

```bash
docker compose up --build -d
# 服务在 http://localhost:8080
curl -s http://localhost:8080/health
# 打开浏览器访问 http://localhost:8080 可见上传/图层控制台
```

数据保存在宿主机 `./data`（bind mount 到容器 `/data`）：

```
./data/layers/<layer_id>/
  base/current.shp|shx|dbf   # 导入时逐字节固化的原始三件套（不可变基线，总长 S）
  state.db                   # SQLite：schema、base_codes 索引、parcels 覆盖层、orders 单号台账、meta 版号
  tmp/                       # 导出时的 SHX 临时暂存（请求结束即删）
```

改端口：`PARCEL_PORT=8081 docker compose up -d`。

### 本地直接运行（Python 3.11+，无第三方依赖）

```bash
python3 app/server.py --host 0.0.0.0 --port 8080 --data-dir ./data
# 或：python3 -m app.server
```

### 跑自检（不需要 Docker）

```bash
python3 scripts/make_samples.py          # 生成 samples/good 与 samples/bad/*
python3 -m unittest discover -s tests    # 引擎单元测试（6 项）
python3 scripts/selftest.py              # 自带服务器+临时数据目录，87 项全流程（含 kill -9/重启/资源计量）
```

对已运行的 Compose 服务跑黑盒套件（不含进程级 kill/IO 计量）：

```bash
python3 scripts/selftest.py --base-url http://localhost:8080
```

---

## 2. API 契约（v1，JSON / UTF-8）

所有响应统一为：成功 `{"ok": true, ...}`；失败
`{"ok": false, "error": {"code": "...", "message": "...", "details": [...]}}`。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 健康检查 |
| GET | `/` | 浏览器控制台（上传表单 + 图层列表） |
| GET | `/api/v1` | 端点目录与批次示例 |
| POST | `/api/v1/layers/import` | 导入三件套（multipart 或 zip） |
| GET | `/api/v1/layers` | 图层列表 |
| GET | `/api/v1/layers/{id}` | 图层元数据、schema、当前地块数、实时包围盒 |
| GET | `/api/v1/layers/{id}/schema` | 字段定义 |
| GET | `/api/v1/layers/{id}/features?code=DK001` | 单地块 GeoJSON Feature |
| GET | `/api/v1/layers/{id}/features?limit=500&offset=0` | 分页 FeatureCollection（`total`） |
| GET | `/api/v1/layers/{id}/features/{code}` | 同上（路径形式，编码需 URL 编码） |
| POST | `/api/v1/layers/{id}/batches` | **提交编辑批次（核心写接口）** |
| PUT | `/api/v1/layers/{id}/features/{code}` | 单地块 upsert（单号取 body/`X-Order-No`） |
| GET | `/api/v1/layers/{id}/orders/{order_no}` | 查询单号回执 |
| GET | `/api/v1/layers/{id}/download` | 流式下载当前开始版本的三件套 zip |

兼容别名：`POST /import`、`POST /api/import`、`GET /layers`、
`POST /api/v1/layers/{id}/edit`、下载路径 `/export`、`/zip`、`/download.zip`。

### 2.1 导入

`multipart/form-data`，二选一：

- 三个文件字段：`shp`、`shx`、`dbf`（文件名任意，按扩展名识别，建议同名）；
- 或一个 zip：字段名 `archive`/`file`/`zip`（zip 内任意目录，递归查找唯一的
  `.shp/.shx/.dbf`，防 zip-slip）。

也支持 `POST` 原始 `application/zip` 请求体。

```bash
curl -X POST http://localhost:8080/api/v1/layers/import \
  -F "shp=@samples/good/parcels.shp" \
  -F "shx=@samples/good/parcels.shx" \
  -F "dbf=@samples/good/parcels.dbf"
```

成功（`201`）：

```json
{"ok": true, "layer": {
  "layer_id": "La3063fd86279", "name": "parcels",
  "code_field": "地块编码", "encoding": "gb18030",
  "version": 1, "record_count": 6,
  "bbox": [500000.0, 3400000.0, 500250.0, 3400215.0],
  "fields": [
    {"name": "地块编码", "type": "C", "length": 12, "decimals": 0},
    {"name": "地块名称", "type": "C", "length": 40, "decimals": 0},
    {"name": "地类代码", "type": "C", "length": 10, "decimals": 0},
    {"name": "面积", "type": "N", "length": 12, "decimals": 2}
  ],
  "files": {"shp": {"name": "parcels.shp", "size": 1000}, "...": "..."},
  "base_total_bytes": 1760}}
```

**任何校验失败都整份拒收（HTTP 400，`IMPORT_REJECTED`），不创建图层。**
`error.details` 给出每个问题的 `file`（文件名）、`reason`（原因）、`offset`
（该文件内 0 基字节偏移），例如：

```json
{"ok": false, "error": {"code": "IMPORT_REJECTED", "message": "三件套校验失败，整份拒收（未创建任何图层）",
 "details": [{"file": "parcels.shp", "reason": "记录号=9，应为连续的 2（记录号必须从 1 起逐条连续）", "offset": 236}]}}
```

### 2.2 编辑批次（原子 + 单号幂等）

```bash
curl -X POST http://localhost:8080/api/v1/layers/Lxxxx/batches \
  -H 'Content-Type: application/json' \
  -d '{
    "order_no": "ORD-20261212-0001",
    "operations": [
      {"op": "upsert", "parcel_code": "DK20260001",
       "geometry": {"type": "Polygon", "coordinates": [[[500000,3400000], ... ]]},
       "attributes": {"地块名称": "新名称", "面积": 1234.56}},
      {"op": "upsert", "parcel_code": "DK20260007",
       "geometry": {"type": "Polygon", "coordinates": [[[...]]]},
       "attributes": {"地块名称": "新增地块"}},
      {"op": "delete", "parcel_code": "DK20260006"}
    ]}'
```

规则：

- `order_no` 必填（也可用请求头 `X-Order-No` / `Idempotency-Key`），层内唯一；
- `op` 为 `upsert`（别名 add/create/update/put）或 `delete`（别名 remove）；
  也接受 GeoJSON `Feature` 形式（`feature.geometry` / `feature.properties`）；
- 几何只接受 `Polygon`（对应 Shape 类型 5）；环至少 3 个顶点，缺闭合点时自动
  补首点闭合；坐标必须有限；
- `attributes` 的键必须是导入 schema 中的字段（`地块编码` 即主键，始终以
  `parcel_code`/键值为准）；C 字段按 GB18030 字节宽度校验，N 字段按宽度/小数位
  校验，超长/非数字整批拒绝；
- **upsert 的属性是合并语义**：只传要改的字段；不传 `geometry` 的 upsert
  保留原几何（适合只改属性）；新地块必须带几何；
- 同一批次内对同一编码的多个操作按顺序最后一个生效；
- 批次先在事务内对“当前已提交状态”做完全校验，再一次性提交：**要么全部生效，
  要么全部不生效**（HTTP 400 `BATCH_INVALID` 时版号与数据不变）；
- **地块编码读写保证（修复项）**：编码按 GB18030 计算字节宽度，必须满足
  ① 编码后不超过 `地块编码` 字段的字节宽度（合法编码可以恰好填满字段）；
  ② 写入 DBF 后能按原编码逐字节读回原码。含 NUL、残字（无法解码的多字节
  起始/尾字节）或超宽的编码一律整批 `400 BATCH_INVALID`，**数据与版号不变，
  单号不被占用、可复用**；删除按编码**精确匹配**，不会误删同前缀地块，因此
  可在同一批内“删问题地块 + 换码补录”；
- 成功返回 `200`：

```json
{"ok": true, "batch": {"replayed": false, "order_no": "ORD-...", "seq": 1, "version": 2,
 "summary": {"upserted": 2, "deleted": 1, "codes": ["DK20260001", "DK20260007", "DK20260006"]}}}
```

幂等与冲突：

- 同一 `order_no` **原样重交**（请求体字节一致）→ 返回首次的 `version` 与摘要，
  `"replayed": true`，不重复写；
- 同一 `order_no` 但**内容不同** → `409 ORDER_CONTENT_CONFLICT`，并带回
  `existing_version`；
- 并发同单号由 SQLite `BEGIN IMMEDIATE` + 主键保证只提交一次。

### 2.3 下载（版本钉住 + 流式 zip）

```bash
curl -L -o layer.zip http://localhost:8080/api/v1/layers/Lxxxx/download
unzip -l layer.zip
```

响应头 `X-Layer-Version: 3` 即本次下载钉住的版本。下载开始时在 SQLite WAL 上
打开一个读快照并读取版号；之后即使客户端慢速读取、其他请求持续提交批次，
本次 zip 始终是**开始下载那一刻**的三件套：删除的地块仍在、改过的属性/几何为
旧值、版号不随传输中途的提交变化。zip 内成员固定为
`<导入名>.shp / .shx / .dbf`，其中：

- `.shp` 记录号按导出顺序重新从 1 连续编号；
- `.shx` 偏移/长度全部按新 `.shp` 重算；
- `.dbf` 记录顺序与 `.shp` 一一对应；
- 文件头包围盒按**剩余（含新增/改几何后）全部地块**重算。

zip 用自带的常量内存流式写入器生成（STORED + data descriptor + 分块 HTTP），
逐记录产出；除一个约 `8N` 字节的 SHX 暂存文件外不缓存整图层，服务 RSS 不随
地块数增长。自检实测（6000 地块、3.14 MB zip）：下载前后服务进程
`VmRSS` 32.6 MiB → 32.7 MiB（增量约 0.1 MiB，断言阈值 120 MiB）。

**下载前坏码审计（修复项）**：在钉住版本、发送任何 HTTP 响应头之前，服务先
逐地块（一次只取一条，内存恒定）校验当前快照里每个编码都能无损写回 DBF。
若存在坏码（NUL、GB18030 残字、超宽等），直接返回
`409 EXPORT_REJECTED_BAD_CODE`，`error.details` 逐条给出问题 `code` 与原因，
**不会先回 200 再在传输中途中断**；快照无坏码时才流式返回可原样回导的 ZIP，
且 SHP/SHX/DBF 按记录逐块对应、编码与几何/属性一致。与纠正批次并发时，以
**下载开始时钉住的版本**为准：该版本有坏码即 409，否则始终返回该版本的 ZIP，
不受下载期间新提交的影响。

---

## 3. 导入校验清单（严格，偏移可定位）

`.shp`：魔数 9994（偏移 0）；头长度字段（偏移 24，16 位字×2）与实际长度；
版本 1000（28）；Shape 类型=5（32，含每条记录内容类型）；头包围盒（36）与全部
坐标重算值一致（容差 1e-7 量级）；记录头 8 字节完整性、记录号从 1 连续
（记录头偏移）；内容长度与 `44+4·NumParts+16·NumPoints` 一致；Part 起始索引
合法（首项 0、严格递增、不越界）；每环 ≥4 点且**首尾点相同（闭合）**，
未闭合时报末点坐标的文件偏移；记录/坐标越界按截断报记录头偏移。

`.shx`：魔数/长度字段/类型；索引区为 8 字节整数倍；条数与 `.shp` 一致；
每条索引的**字节偏移×2 等于对应 `.shp` 记录头偏移**、内容长度等于 SHP 记录
内容长度（报错定位到索引条目偏移字段 `100+8i` 或其 +4）。

`.dbf`：版本字节 0x03/0x83；记录数（偏移 4）、表头长度（8）、记录长度（10）
与字段描述符重算一致；`0x0D` 结束符；字段名 11 字节、类型仅 `C/N`
（报描述符 +11 偏移）、宽度/小数合法；记录区按 `表头长+记录数×记录长`
检查截断；删除标记只能是 `0x20`；N 字段 ASCII 数值合法；C 字段按
GB18030（兼容 UTF-8 命名）**严格解码，不做替换字符兜底**：任何无法解码的
残字（如 11 个 ASCII 后接 `0x81`）或内嵌 NUL（`0x00`）都整层拒收，
`details` 给出文件名、原因和**出错字节在 .dbf 内的 0 基偏移**；必须存在名为
**地块编码** 的 C 字段；编码非空且**全表唯一**（重复时报第二条记录的键值偏移）；
尾部只允许单个 `0x1A` EOF。

跨文件：三者条数必须相等；SHP 第 i 条与 DBF 第 i 条按序对应。

> 设计上“先全部解析校验、后落盘”：校验阶段只读暂存文件，失败时不创建
> `layers/<id>`，上传暂存目录由请求结束清理，因此不会留下新旧混杂的半套图层。

---

## 4. 硬约束如何落实

| 要求 | 实现 | 自检证据 |
|---|---|---|
| 只收类型 5 + dBASE III C/N + 地块编码唯一 | `app/shapefile.py` 严格解析 | 好样本通过；16 坏样本全部 400 + 文件名/原因/偏移 |
| 长度/记录号/索引偏移/条数/包围盒/截断/环未闭合 → 整份拒收 | 三类文件逐项校验，首错即带偏移 | `scripts/selftest.py::test_bad_corpus` 87 项中的 16 项 |
| 批次整批生效或全不生效 | 单 SQLite 事务（`BEGIN IMMEDIATE`）校验+写覆盖层+单号+版号 | 6 类非法批次后版号不变 |
| 单号幂等；同号原样回原版号；内容变 409 | `orders` 表主键 + 请求体 SHA-256 | 重放 `replayed=true/v2`；改值 → 409 |
| 删除后记录号连续、包围盒重算 | 导出两遍规划+流式重建 SHP/SHX/DBF | 删 DK6 增 DK7 后 codes/序号/bbox 断言 |
| 慢下载时照常编辑且拿到开始版本 | WAL 读快照在下载连接上 `BEGIN` 钉住；流式 zip | 120KB 前缀慢读期间提交改名，旧 zip 为旧名，新下载为新名 |
| 导出内存不随图层增长 | 逐记录生成；SHX 落临时文件；HTTP 分块背压 | 6000 地块下载 RSS 增量断言 |
| 改一个地块写盘量不随图层增长 | 只 upsert 该 code 的覆盖行 + 单行单号/meta；SQLite 页级写 | 6000 地块上单地块编辑 `/proc/<pid>/io write_bytes` 增量 **≈72 KiB** |
| 空闲卷占用 ≤ 三件套总长 2 倍 + 4 MiB | 基线三件套 1 份 + 小型 SQLite 覆盖层；无增长型 WAL/日志 | 自检对小/大图层目录与 data 总量分别断言 |
| kill -9 多次重启只保留已回执批次、版号续增 | 批次提交=SQLite 事务 fsync 后才回包；重启自动恢复；版号存 meta 单调 | 连续 3 次 SIGKILL+重启；3 个旧单号全部回原版本，新批次 v9→v11 |
| Docker Compose 启动 | `Dockerfile`（python:3.11-slim，零依赖）+ `docker-compose.yml`（健康检查、`./data` 持久化） | 本地以相同启动命令跑完全部自检 |

存储中**不保留无限增长的请求日志**：每图层只有不可变基线 `base/`、
每地块最新覆盖行 `parcels`、每单号一条台账 `orders`、极小 `meta`。
重复修改同一地块只是同一行的 UPDATE（SQLite 页内写），不会追加全量历史。

---

## 5. 坏样本（`samples/bad/`，每个目录一套完整三件套）

| 目录 | 篡改点 | 期望定位 |
|---|---|---|
| `01-shp-length-mismatch` | SHP 头长度字 +2 | `parcels.shp:24` 长度 |
| `02-shp-bad-magic` | 魔数改 1234 | `parcels.shp:0` 魔数 |
| `03-shp-wrong-type` | 头 Shape 类型改 1 | `parcels.shp:32` 类型 5 |
| `04-shp-bad-bbox` | 头 Xmin 改 999999 | `parcels.shp:36` 包围盒 |
| `05-shp-bad-record-number` | 第 2 条记录号改 9 | `parcels.shp` 记录头偏移 236 |
| `06-shp-truncated` | 末记录截去 36 字节并修正头长度 | 末记录头偏移 864，截断 |
| `07-ring-unclosed` | 第 5 地块环去掉闭合点 | 末点偏移 832，未闭合 |
| `08-shx-bad-offset` | 第 2 条索引偏移 +2 字 | `parcels.shx:108` 索引偏移 |
| `09-shx-length-mismatch` | SHX 头长度字 -1 | `parcels.shx:24` 长度 |
| `10-shx-count-extra` | SHX 追加 1 条索引 | `parcels.shx:148` 条数 |
| `11-dbf-count-mismatch` | 删 1 条 DBF 记录并改计数 | `parcels.dbf:4` 条数 |
| `12-duplicate-code` | 第 6 条编码改成 DK20260001 | `parcels.dbf:537` 重复键 |
| `13-dbf-bad-field-type` | 面积字段 N→D | `parcels.dbf:139` 字段类型 |
| `14-missing-code-field` | 删除地块编码字段 | `parcels.dbf:32` 缺唯一键 |
| `15-mixed-new-old` | 6 条 SHP 配 4 条 DBF（新旧混杂） | `parcels.dbf:4` 条数 |
| `16-dbf-truncated` | DBF 尾部截 25 字节 | `parcels.dbf:587` 截断 |

清单（含每个用例期望的文件扩展名与原因关键词）在 `samples/manifest.json`，
由 `scripts/make_samples.py` 可重复生成；`samples/good/` 是 6 地块、
含孔洞环、GBK 中文属性的合法样例，`samples/good.zip` 是其 zip 打包。

---

## 6. 目录结构

```
app/
  shapefile.py   # SHP/SHX/DBF 解析+严格校验+序列化+GeoJSON 多边形规范化（核心）
  storage.py     # SQLite 图层存储、原子批次、单号台账、WAL 快照、流式导出规划
  multipart.py   # 流式 multipart 解析、安全 zip 解压、三件套收集
  zipstream.py   # 常量内存流式 ZIP 写入器 + HTTP chunked sink
  errors.py      # ApiError / OrderConflict
  server.py      # ThreadingHTTPServer 路由、JSON API、控制台页面、下载
scripts/
  make_samples.py  # 生成好样本/16 坏样本/大图层
  selftest.py      # 87 项端到端自检（可自带服务器或 --base-url）
tests/
  test_shapefile.py
samples/
  good/  good.zip  manifest.json  bad/<16 用例>/
Dockerfile  docker-compose.yml  requirements.txt  .dockerignore  .gitignore
```

## 7. 备注与边界

- 服务监听 `0.0.0.0:8080`（容器内），单进程多线程；每个下载请求独占一个
  SQLite 只读快照连接，编辑使用短写连接，WAL 允许读写并发不互相阻塞。
- 上传/JSON 体有大小上限（默认单部分 4 GiB、JSON 256 MiB，可用
  `PARCEL_MAX_JSON_MB` 调整）；超限返回 413。
- 坐标/属性按 dBASE 固定宽度与 GB18030 处理；导出的 DBF 始终写 `0x03` 版本、
  `0x1A` EOF，字段名与中文值用 GB18030（中文“地块编码”为 8 字节，适配 11 字节
  字段名）。每条导出记录严格等于声明的 `record_len`：C 字段空格右填充、N 字段
  空值按 dBASE 约定填整字段空格（修复了空 N 字段导致记录变短、后续字段/记录
  错位、ZIP 无法回导的问题）；字符一律严格编码，绝不写替换字符。
- 本服务不依赖 GDAL/ogr；生成与校验均由内置二进制引擎完成，便于在精简
  `python:3.11-slim` 镜像中离线构建（基础镜像需可拉取）。
