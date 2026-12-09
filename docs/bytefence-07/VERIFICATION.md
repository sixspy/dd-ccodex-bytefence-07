# bytefence-07 / SMP-OVERLAP-07 落地与验证报告

> 任务编号：**bytefence-07**　复现条件：**SMP-OVERLAP-07**（两段声明覆盖同一字节区间，正式区基线已知）
> 主链路：**区间重叠声明禁双写正式区**
> 当班选定路径（单选，不与另一路径混用）：**甲路径 · 先到认领（first-claim-wins）**

## 1. 选定语义（结局单选）

- 一段「区间声明」是 BF02 容器内新增的 `0x0008` TLV，value 编码为
  `u32 start(BE) + u32 length(BE) + u16 id_len(BE) + declaration_id UTF-8`，
  区间按半开 `[start, start+length)` 解释；端点相接不算重叠。编解码/判定唯一真源：
  `backend/bytefence/codec/region.py`。
- SMP-OVERLAP-07 固定剧本：声明 `SMP-OVERLAP-07-A` 与 `SMP-OVERLAP-07-B` 同圈区间
  `[0x0C00, 0x0C40)`（64 B）。
- 同一 `session_code` 内：先到声明 **accepted**，其业务记录在 `official_records`
  **净增恰好一笔**；后到重叠声明 **overlap_rejected**，回包携带赢家，落
  `overlap_claims(status=rejected)` 与 `ingest_rejects`，败方在重叠拒写面**可见拒绝**。
- **乙路径（后到进隔离草稿 → 裁定 → 晋升且草稿不双计）本刀不实现、不提供入口**，
  避免两边语义混用。乙路径要求不作为本次当班结局。

## 2. 假绿三面同时达标

| 面 | 落点 | 达标证据 |
| --- | --- | --- |
| 重叠拒写面 | `GET /api/fence/codec/overlap-regions/board`、投喂台「区间重叠拒写面 · bytefence-07」面板（`frontend/js/overlap_desk.js`）、切口回包 `accepted=false`+`winner`+`rejection.visible` | 探针 32 项 CHECK 全过；浏览器截图 `screenshots/03-overlap-scenario-result.png` |
| 正式记录册 | `official_records` 赢家一笔；`GET /records`、正式记录册页；种子基线 1 → 复现后 2 | 探针断言 `baseline=1 after=2`、有 A 无 B；pytest `test_smp_overlap_07_path_a_single_formal_and_visible_loser` |
| 齐套指示面 | `/api/fence/perf/snapshot` 新增 `kit`（双成=红 / 拦截冲突=琥珀 / 干净=绿）与 `overlap_guard`；看板「齐套灯（含重叠防护）」卡 | 冲突后实测 `kit=amber`；注入双成脏账时 `kit=red`（`test_kit_light_turns_red_on_double_write`）；截图 `08-stability-board.png` |

任一缺失即视为假绿未完成——本次三面在同一次真实运行中由同一探针连续校验。

## 3. 并发第二轴：持续投喂零双成、无超时崩溃

三层防双成：

1. 进程级决策锁 `overlap_regions._DECISION_LOCK`，持锁跨越「开事务→判定→写入→提交」；
2. 每个判定在 `BEGIN IMMEDIATE` 写事务内做重叠复检，连接 `busy_timeout=8000`；
3. 存储层硬约束：`CREATE UNIQUE INDEX ux_overlap_accepted_span
   ON overlap_claims(session_code, interval_fingerprint) WHERE status='accepted'`，
   跨连接竞态下第二个 accepted 被 `IntegrityError` 拦下并改判拒写。

实测（真实 uvicorn + 真实 HTTP + 真实 SQLite，`docs/bytefence-07/verify-output.txt`）：

- SMP 剧本 A/B：基线 1 → 终态 2，恰好 +1；B 可见拒绝且指向 A（claim#1）。
- 单区间 **32 路屏障齐发**：恰好 1 胜 31 拒，0 错误，墙钟约 1.49 s。
- 持续 **3 轮 × 12 区间 × 8 路 = 288 投**：每区间恰好一胜。
- 服务端压测端点 **16 区间 × 8 路 = 128 投**：accepted=16、rejected=112、error=0。
- 合计 HTTP 投递 **448 次，请求错误 0**；延迟 p95 ≈ 0.98 s、max ≈ 1.47 s（超时阈值 30 s）。
- 压测后全局复检 `double_write_violations=0`，齐套灯未亮红。
- pytest 内另有 24 线程服务锁对打、16 线程**绕过进程锁直走 DB 事务**的竞态用例，
  以及 128 次 `run_overlap_stress` 断言，全部通过。

## 4. 五个收工可见页面（真实浏览器走查，零 console/page error）

`scripts/ui_walkthrough_bytefence_07.py` 用 Playwright/Chromium 真实登录并操作：
登录 → 样本投喂台（含重叠拒写面）→ 切口 7 按钮驱动 A→B 复现 → 页内压测 →
解码预览（显示 `区间 [0x0C00,0x0C40) · 声明 SMP-OVERLAP-07-A · 指纹 …`）→
正式记录册 → 隔离草稿台 → 内存与稳定看板。9+1 张截图在 `screenshots/`：

- `01-login.png` 登录页
- `02-ingest-overlap-initial.png` 投喂台+重叠面初始
- `03-overlap-scenario-result.png` **A 认领/B 拒写裁决卡+流水**
- `04-overlap-stress.png` 页内 128 投压测报告
- `05-decode-preview.png` / `05b-decode-preview-region.png` 解码预览含区间字段
- `06-official-registry.png` 正式记录册（含 SMP-OVERLAP-07-A 与压测赢家）
- `07-isolate-desk.png` 隔离草稿台（种子畸形草稿，未被甲路径重叠拒写污染）
- `08-stability-board.png` **齐套灯琥珀 + 重叠防护计数**
- `09-ingest-final.png` 终态投喂台

前端 Vue 已本地化 vendored 到 `frontend/vendor/vue.global.prod.js`，离线可开。

## 5. 复现命令

```bash
# 依赖（仓库 requirements.txt；Debian 需 venv 或 --break-system-packages）
python3 -m pip install -r requirements.txt

# 全量测试：25 passed（含 tests/test_overlap_07.py 11 项）
python3 -m pytest -q

# 起真实服务（本地默认 data/bytefence.sqlite；Compose 为 14717->14711）
BYTEFENCE_DB=data/bytefence.sqlite python3 -m uvicorn backend.bytefence.app:app --port 14711

# 黑盒终端探测：32/32 CHECK（功能三面 + 448 次并发）
python3 scripts/verify_bytefence_07.py --base-url http://127.0.0.1:14711

# 真实浏览器走查截图（可选；本机需 playwright chromium 与系统库）
python3 scripts/ui_walkthrough_bytefence_07.py --base-url http://127.0.0.1:14711 --stress
```

接口清单见根目录 `README.md`「切口 7 落地」一节。

## 6. 变更文件

- 新增：`backend/bytefence/codec/region.py`（区间线格式/重叠判定）、
  `tests/test_overlap_07.py`（11 测试）、`scripts/verify_bytefence_07.py`、
  `scripts/ui_walkthrough_bytefence_07.py`、`frontend/js/overlap_desk.js`、
  `frontend/vendor/vue.global.prod.js`、`docs/bytefence-07/`（本报告+证据）。
- 修改：`codec/overlap_regions.py`（空桩 → 甲路径完整引擎+看板+压测）、
  `codec/frame.py`（TAG_REGION/DecodeOk.raw/预览区间树）、`db.py`（overlap_claims 表+唯一索引+busy_timeout）、
  `routes_cuts.py`（block 契约扩展 + scenario/board/scenario-run/stress 路由）、
  `routes_read.py` 与 `stream/decode_ingest.py`（主投喂链接入同一引擎）、
  `perf/snapshot.py`（kit/overlap_guard）、`vocab.py`、`seed` 夹具 `fixtures/samples.json`（SMP-OVERLAP-07）、
  前端 `shell.js / stability_board.js / ingest_desk.js / decode_preview.js / index.html / css/fence.css`、
  `tests/test_cuts.py`（已实现的 7 号刀移出 pending 空桩 sweep）、`README.md`。

## 7. 验证结论

功能复现、三面一致性、并发零双成、无超时崩溃、五个页面真实渲染均已在运行中的系统上
实测通过（非静态读码推断）。**BYTEFENCE-07 完成。**
