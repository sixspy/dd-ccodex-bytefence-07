# 畸形字节流对抗编解码台（bytefence）

## 所属领域与场景

- **所属领域：系统与存储**
- **子方向：畸形字节流对抗编解码**
- **产品：嵌套 TLV 容器 BF02 的投喂/解码/正式册/隔离草稿/内存稳定看板**
- **正交说明：与 `projects/42-siloflux`（筒仓探头分片）不同机理，不考仓温/切流**

## 一键起环境

```bash
cd projects/43-bytefence
docker compose up -d --build
```

浏览器访问 `http://127.0.0.1:14717` ，工号 **fence01** / 口令 **fence01**。

本地开发（推荐跑题反馈）：

```bash
cd projects/43-bytefence
pip install -r requirements.txt
set BYTEFENCE_DB=data/bytefence.sqlite
uvicorn backend.bytefence.app:app --reload --port 14711
python -m pytest
```

环境变量 `BYTEFENCE_DB` 默认本地 `data/bytefence.sqlite`；Compose 内为 `/data/bytefence.sqlite`。

## 页面

| 页面 | 说明 |
| --- | --- |
| 登录 | 编解码值班登录 |
| 样本投喂台 | 十六进制/Base64 样本追加投喂与目录夹具 |
| 解码预览 | TLV 树预览与整包一次写入 |
| 正式记录册 | 解码成功的正式业务记录 |
| 隔离草稿台 | 畸形样本拒写后的隔离痕迹 |
| 内存与稳定看板 | 解码堆、尖峰、首包与齐套绿 |

## 容器格式（BF02）

字节序均为大端（BE）：

| 偏移 | 长度 | 含义 |
| --- | ---: | --- |
| 0 | 4 | 魔数 ASCII `BF02` |
| 4 | 1 | `version` 版本号 |
| 5 | … | TLV 序列：`tag` u16、`len` u32、value 字节 |

可选标签：`0x0001` 载荷 JSON、`0x0002` 嵌套容器、`0x0003` deflate 包裹、`0x0004` 字典项、`0x0005` 字典引用（u16 id）、`0x0006` 前一值 CRC32、`0x0007` 对齐填充。

投喂：`POST /api/fence/ingest/chunk`，字段 `session_code`、`stream_id`、`body`（hex/base64）、`encoding`。合法帧写入 `official_records`；基础畸形拒收并记隔离/拒收，**进程不崩**（主链路已实现浅树解析与结构化拒写）。

## 主接口

- `GET /api/fence/health`
- `POST /api/fence/session/enter` / `leave`
- `GET /api/fence/samples`、`/sessions`、`/records`、`/isolated`、`/buffers`
- `POST /api/fence/ingest/chunk`、`/ingest/oneshot`、`/decode/preview`
- `GET /api/fence/perf/snapshot`

十五个切口见 [CUTS.md](./CUTS.md)。

## 种子

`fixtures/`：≥5 样本夹具（合法 + 多种畸形）、≥2 路解码会话、正式记录、隔离草稿、半包缓冲与内存快照种子行。

## 切口 7 落地：bytefence-07 / SMP-OVERLAP-07（区间重叠声明禁双写正式区）

**当班选定路径（单选，不与乙路径混用）：甲路径 · 先到认领（first-claim-wins）。**

- 线格式：BF02 容器内新增 `0x0008 区间声明` TLV，value = `u32 start(BE) + u32 len(BE) + u16 id_len + id UTF-8`，区间为半开 `[start, start+len)`；判定见 `backend/bytefence/codec/region.py`。
- 语义：同一 `session_code` 内，先到的重叠声明 `accepted` 并向 `official_records` 净增恰好一笔；后到重叠声明 `overlap_rejected`，回包带回赢家，落 `overlap_claims(status=rejected)` 与 `ingest_rejects`，败方在「区间重叠拒写面」可见拒绝。不实现乙路径的草稿待裁/晋升。
- 并发零双成三重保障：进程级决策锁跨事务持有（`overlap_regions._DECISION_LOCK`）、`BEGIN IMMEDIATE` 写事务内复检 + `busy_timeout`、`overlap_claims` 上 `(session_code, interval_fingerprint) WHERE status='accepted'` 部分唯一索引兜底。
- 三面同时达标：重叠拒写面（`GET /api/fence/codec/overlap-regions/board` 与投喂台「区间重叠拒写面」面板）、正式记录册（基线 +1 硬断言）、齐套指示面（`/api/fence/perf/snapshot` 的 `kit`：双成=红、拦截冲突=琥珀、干净=绿；看板新增「齐套灯（含重叠防护）」卡）。
- 主投喂链 `/ingest/chunk`、`/ingest/oneshot` 识别含 `0x0008` 的帧并走同一引擎，样本目录新增 `SMP-OVERLAP-07`。

接口：

| 方法/路径 | 说明 |
| --- | --- |
| `GET /api/fence/codec/overlap-regions/scenario` | 返回 SMP-OVERLAP-07 固定 A/B 两段声明 hex 与区间 `[0x0C00,0x0C40)` |
| `POST /api/fence/codec/overlap-regions/block` | 提交一段声明（`{session_code, hex_body}`，另支持 `declaration_id/region_start/region_len` 结构化字段） |
| `GET /api/fence/codec/overlap-regions/board?session_code=` | 拒写面看板：计数、双成违规复检、灯态、声明流水 |
| `POST /api/fence/codec/overlap-regions/scenario/run` | 一键 A→B 复现，回传基线/终态计数与 `ok` |
| `POST /api/fence/codec/overlap-regions/stress` | 服务端并发对打压测（`{intervals, contenders}`），每区间须恰一胜 |

验证（禁止只靠读源码）：

```bash
# 单元/并发测试（25 项全绿，含 tests/test_overlap_07.py 的 11 项）
/tmp/bytefence-venv/bin/python -m pytest -q          # 或 pip install -r requirements.txt 后 python -m pytest

# 起真实服务后跑黑盒终端探测（32 项 CHECK + 448 次并发投递，零双成零错误）
BYTEFENCE_DB=data/bytefence.sqlite uvicorn backend.bytefence.app:app --port 14711
python scripts/verify_bytefence_07.py --base-url http://127.0.0.1:14711

# 真实浏览器走查五个收工页面并截图（可选，需 playwright chromium）
python scripts/ui_walkthrough_bytefence_07.py --base-url http://127.0.0.1:14711 --stress
```

页面：登录后「样本投喂台」页下方即「区间重叠拒写面 · bytefence-07」面板（含 A/B 复现按钮、裁决卡、流水表、压测按钮）；底部切口坞第 7 刀按钮会直接驱动该复现；「内存与稳定看板」的齐套灯已纳入重叠防护灯态。