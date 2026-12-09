#!/usr/bin/env python3
"""bytefence-07 / SMP-OVERLAP-07 终端探测脚本（黑盒，走真实 HTTP）。

用法：
    python scripts/verify_bytefence_07.py --base-url http://127.0.0.1:14711 \
        --username fence01 --password fence01 --session DEC-2508A

它会：
  1. 登录并拉取五个收工页面所需的静态资产与只读接口；
  2. 复现 SMP-OVERLAP-07：基线计数 → 声明甲先到 → 声明乙同区间重叠；
  3. 逐项校验三面：重叠拒写面（回包+看板）、正式记录册（基线+1、无双胞胎）、
     齐套指示面（kit 灯态与双成违规计数）；
  4. 持续并发对打：单区间 32 路齐发 + 多区间多轮波次 + 服务端压测端点，
     硬断言每区间恰好一胜、零错误/超时、零双成；
  5. 打印 CHECK 清单并以退出码表达总判定（0=全过，1=有失败）。

仅依赖标准库 + httpx（项目 requirements 已含）。
"""

from __future__ import annotations

import argparse
import json
import random
import struct
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import httpx

PASS = "PASS"
FAIL = "FAIL"

checks: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    checks.append((name, bool(ok), detail))
    print(f"[{PASS if ok else FAIL}] {name}" + (f" — {detail}" if detail else ""))
    return bool(ok)


def tlv(tag: int, value: bytes) -> bytes:
    return struct.pack(">HI", tag, len(value)) + value


def region_value(decl_id: str, start: int, length: int) -> bytes:
    pid = decl_id.encode("utf-8")
    return struct.pack(">IIH", start, length, len(pid)) + pid


def declaration_hex(decl_id: str, start: int, length: int) -> str:
    body = tlv(0x0008, region_value(decl_id, start, length))
    return (b"BF02" + bytes([1]) + body).hex()


class Probe:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.base = args.base_url.rstrip("/")
        self.client = httpx.Client(base_url=self.base, timeout=args.timeout)
        self.token = ""
        self.headers: dict[str, str] = {}
        self.run_tag = f"PROBE-{int(time.time())%100000}-{random.randrange(1000,9999)}"

    def call(self, method: str, path: str, **kw) -> httpx.Response:
        headers = dict(self.headers)
        headers.update(kw.pop("headers", None) or {})
        return self.client.request(method, path, headers=headers, **kw)

    # -- 步骤 -----------------------------------------------------------------
    def health_and_assets(self) -> bool:
        ok = True
        r = self.client.get("/api/fence/health")
        ok &= check("health 200", r.status_code == 200 and r.json().get("ok") is True, r.text[:120])

        r = self.client.get("/")
        ok &= check("页面壳 index.html 可访问且含标题", r.status_code == 200 and "畸形字节流对抗编解码台" in r.text)
        for asset, marker in [
            ("/css/fence.css", "overlap-desk"),
            ("/js/shell.js", "overlap-desk"),
            ("/js/overlap_desk.js", "SMP-OVERLAP-07"),
            ("/js/stability_board.js", "kit-dot"),
            ("/js/ingest_desk.js", "overlap_decisions"),
            ("/vendor/vue.global.prod.js", "Vue"),
        ]:
            rr = self.client.get(asset)
            ok &= check(f"静态资产 {asset}", rr.status_code == 200 and marker in rr.text, f"status={rr.status_code}")

        r = self.client.get("/api/fence/records")
        ok &= check("未登录访问受保护接口返回 401", r.status_code == 401, f"status={r.status_code}")
        return ok

    def login(self) -> bool:
        r = self.client.post(
            "/api/fence/session/enter",
            json={"username": self.args.username, "password": self.args.password},
        )
        if not check("登录 fence01", r.status_code == 200, r.text[:160]):
            return False
        self.token = r.json()["token"]
        self.headers = {"Authorization": f"Bearer {self.token}"}
        return True

    def surfaces_present(self) -> bool:
        ok = True
        samples = self.call("GET", "/api/fence/samples").json()
        hit = [s for s in samples if s.get("sample_code") == "SMP-OVERLAP-07"]
        ok &= check("样本目录含 SMP-OVERLAP-07", len(hit) == 1 and bool(hit[0].get("hex_preview")),
                    json.dumps(hit[0], ensure_ascii=False)[:180] if hit else "缺失")

        for name, path, marker in [
            ("正式记录册数据", "/api/fence/records", "record_id"),
            ("样本投喂台目录", "/api/fence/samples", "sample_code"),
            ("隔离草稿台数据", "/api/fence/isolated", "reason"),
            ("内存与稳定看板快照", "/api/fence/perf/snapshot", "decode_heap_kb"),
        ]:
            r = self.call("GET", path)
            ok &= check(f"收工页面接口·{name}", r.status_code == 200 and marker in r.text, f"status={r.status_code}")

        drafts = self.call("GET", f"/api/fence/isolated?session_code={self.args.session}").json()
        ok &= check("隔离草稿台有种子/拒写痕迹", isinstance(drafts, list) and len(drafts) >= 1, f"{len(drafts)} 条")

        # 解码预览能解析 0x0008 区间声明
        spec = self.call("GET", "/api/fence/codec/overlap-regions/scenario").json()
        preview = self.call("POST", "/api/fence/decode/preview",
                            json={"session_code": self.args.session, "body": spec["declarations"][0]["hex"], "encoding": "hex"}).json()
        tree_text = json.dumps(preview, ensure_ascii=False)
        ok &= check("解码预览识别 0x0008 区间声明",
                    preview.get("ok") is True and "区间声明" in tree_text and "0x0C00" in tree_text,
                    tree_text[:200])
        return ok

    def reproduce_scenario(self) -> bool:
        ok = True
        session = self.args.session
        baseline = self.call("GET", f"/api/fence/records?session_code={session}").json()
        baseline_ids = {r["record_id"] for r in baseline}
        baseline_count = len(baseline)
        print(f"  · 正式区基线：会话 {session} 现有 {baseline_count} 条记录 {sorted(baseline_ids)}")

        spec = self.call("GET", "/api/fence/codec/overlap-regions/scenario").json()
        ok &= check("剧本声明固定区间 [0x0C00,0x0C40)",
                    spec["interval"]["start"] == 0x0C00 and spec["interval"]["length"] == 0x40)
        ok &= check("结局单选路径甲", spec.get("path_choice") == "A" and spec.get("policy") == "A-first-claim-wins")

        ra = self.call("POST", "/api/fence/codec/overlap-regions/block",
                       json={"session_code": session, "hex_body": spec["declarations"][0]["hex"]})
        va = ra.json()
        ok &= check("甲声明（先到）200 且认领成功",
                     ra.status_code == 200 and va.get("accepted") is True and va.get("decision") == "first_claim_wins",
                     va.get("detail", "")[:160])

        rb = self.call("POST", "/api/fence/codec/overlap-regions/block",
                       json={"session_code": session, "hex_body": spec["declarations"][1]["hex"]})
        vb = rb.json()
        ok &= check("乙声明（同区间后到）200 且可见拒绝",
                     rb.status_code == 200 and vb.get("accepted") is False
                     and vb.get("decision") == "overlap_rejected"
                     and vb.get("winner", {}).get("declaration_id") == "SMP-OVERLAP-07-A"
                     and bool(vb.get("rejection", {}).get("visible")),
                     vb.get("detail", "")[:200])

        after = self.call("GET", f"/api/fence/records?session_code={session}").json()
        after_ids = [r["record_id"] for r in after]
        ok &= check("正式记录册相对基线恰好净增 1 笔",
                     len(after) == baseline_count + 1, f"baseline={baseline_count} after={len(after)}")
        ok &= check("正式册有甲无乙（无双胞胎脏记录）",
                     "SMP-OVERLAP-07-A" in after_ids and "SMP-OVERLAP-07-B" not in after_ids,
                     f"新增={[i for i in after_ids if i not in baseline_ids]}")

        board = self.call("GET", f"/api/fence/codec/overlap-regions/board?session_code={session}").json()
        summ = board["summary"]
        ok &= check("重叠拒写面看板：accepted=1/rejected>=1/双成=0",
                     summ["accepted"] >= 1 and summ["rejected"] >= 1
                     and summ["double_write_violations"] == 0 and summ["guard_ok"] is True,
                     json.dumps(summ, ensure_ascii=False))
        pair = {c["declaration_id"]: c["status"] for c in board["claims"]}
        ok &= check("看板留痕甲乙状态", pair.get("SMP-OVERLAP-07-A") == "accepted"
                     and pair.get("SMP-OVERLAP-07-B") == "rejected", json.dumps(pair, ensure_ascii=False)[:200])

        perf = self.call("GET", "/api/fence/perf/snapshot").json()
        kit = perf.get("kit", {})
        ok &= check("齐套指示面不假绿：冲突后琥珀/红且双成违规为 0",
                     perf.get("overlap_guard", {}).get("double_write_violations") == 0
                     and kit.get("state") in ("amber", "red"),
                     f"kit={kit.get('state')} label={kit.get('label')}")
        return ok

    def _fire_wave(self, session: str, start: int, jobs: list[tuple[int, str]], concurrency: int,
                   barrier: threading.Barrier | None = None) -> list[dict]:
        """jobs: [(interval_key, decl_id), ...] 同一 start 区间；并发 POST。"""
        results: list[dict] = []
        lock = threading.Lock()

        def one(key: int, decl_id: str) -> None:
            if barrier is not None:
                barrier.wait(timeout=30)
            t0 = time.perf_counter()
            try:
                r = self.call("POST", "/api/fence/codec/overlap-regions/block",
                               json={"session_code": session, "hex_body": declaration_hex(decl_id, start, 64)},
                               timeout=self.args.timeout)
                ms = (time.perf_counter() - t0) * 1000
                data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
                with lock:
                    results.append({"key": key, "decl": decl_id, "status": r.status_code,
                                    "accepted": bool(data.get("accepted")),
                                    "decision": data.get("decision"), "ms": ms, "error": None})
            except Exception as exc:  # noqa: BLE001
                with lock:
                    results.append({"key": key, "decl": decl_id, "status": 0, "accepted": False,
                                    "decision": None, "ms": (time.perf_counter() - t0) * 1000,
                                    "error": f"{type(exc).__name__}: {exc}"})

        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            futs = [pool.submit(one, key, decl_id) for key, decl_id in jobs]
            for f in as_completed(futs):
                f.result(timeout=self.args.timeout + 10)
        return results

    def concurrency_stress(self) -> bool:
        ok = True
        session = self.args.session
        latencies: list[float] = []
        total_posts = 0
        total_errors = 0

        # 1) 单区间 32 路齐发（经典两路抢区间的放大版），屏障保证真正同时起跑
        start = 0x30000 + random.randrange(0, 0xFFFF)
        n = self.args.hammer
        barrier = threading.Barrier(n)
        jobs = [(0, f"{self.run_tag}-HAMMER-W{w:02d}") for w in range(n)]
        t0 = time.perf_counter()
        res = self._fire_wave(session, start, jobs, n, barrier=barrier)
        wall = (time.perf_counter() - t0) * 1000
        total_posts += len(res)
        errs = [r for r in res if r["error"] or r["status"] != 200]
        winners = [r for r in res if r["accepted"]]
        losers = [r for r in res if r["decision"] == "overlap_rejected"]
        total_errors += len(errs)
        latencies.extend(r["ms"] for r in res)
        ok &= check(f"单区间 {n} 路同时对打：恰好 1 胜 {n-1} 拒、无超时/崩溃",
                     len(errs) == 0 and len(winners) == 1 and len(losers) == n - 1,
                     f"winners={len(winners)} losers={len(losers)} errors={len(errs)} wall={wall:.0f}ms"
                     + (f" first_err={errs[0]['error']}" if errs else ""))

        # 2) 多区间多轮持续波次：每轮 K 个新区间，每区间 C 路同发
        rounds = self.args.rounds
        k = self.args.intervals
        c = self.args.contenders
        for rnd in range(rounds):
            base = random.randrange(0x100000, 0x70000000) // 0x10000 * 0x10000
            for key in range(k):
                istart = base + key * 0x1000
                b = threading.Barrier(c)
                jobs = [(key, f"{self.run_tag}-R{rnd}K{key:02d}W{w:02d}") for w in range(c)]
                res = self._fire_wave(session, istart, jobs, c, barrier=b)
                total_posts += len(res)
                errs = [r for r in res if r["error"] or r["status"] != 200]
                wins = [r for r in res if r["accepted"]]
                total_errors += len(errs)
                latencies.extend(r["ms"] for r in res)
                if errs or len(wins) != 1:
                    ok &= check(f"持续波次 r{rnd} 区间 K{key} 零双成", False,
                                f"winners={len(wins)} errors={errs[:1]}")
                    break
            else:
                continue
            break
        else:
            ok &= check(f"持续并发 {rounds} 轮 × {k} 区间 × {c} 路（{rounds*k*c} 投）全部每区间一胜", True)

        # 3) 服务端压测端点（进程内线程池 + 同一引擎）
        r = self.call("POST", "/api/fence/codec/overlap-regions/stress",
                      json={"session_code": session, "intervals": 16, "contenders": 8}, timeout=120)
        report = r.json() if r.status_code == 200 else {}
        ok &= check("服务端压测端点 16×8 报告 ok",
                     r.status_code == 200 and report.get("ok") is True,
                     json.dumps({k2: report.get(k2) for k2 in ("total_submissions", "accepted_total",
                                                                 "rejected_total", "error_count",
                                                                 "bad_intervals", "elapsed_ms")}, ensure_ascii=False))
        total_posts += int(report.get("total_submissions", 0))

        # 终态三面复检：全局看板不得有任何双成组，灯不得红
        board = self.call("GET", f"/api/fence/codec/overlap-regions/board?session_code={session}").json()
        summ = board["summary"]
        ok &= check("压测后正式册/看板零双成违规", summ["double_write_violations"] == 0,
                    json.dumps(summ, ensure_ascii=False))
        perf = self.call("GET", "/api/fence/perf/snapshot").json()
        ok &= check("压测后齐套灯未亮红（无脏账）", perf.get("kit_state") != "red",
                    f"kit_state={perf.get('kit_state')}")

        latencies.sort()
        p95 = latencies[min(len(latencies) - 1, int(len(latencies) * 0.95))] if latencies else 0
        mx = max(latencies) if latencies else 0
        print(f"  · 压测合计 HTTP 投递 {total_posts} 次，请求错误 {total_errors}；"
              f"延迟 p95={p95:.0f}ms max={mx:.0f}ms（超时阈值 {self.args.timeout}s）")
        ok &= check("全程无超时/崩溃（错误计数为 0）", total_errors == 0)
        return ok

    def run(self) -> int:
        print(f"=== bytefence-07 / SMP-OVERLAP-07 终端探测 @ {self.base} ===")
        if not self.health_and_assets():
            print("!! 基础资产探测失败，后续中止")
            self._summary()
            return 1
        if not self.login():
            self._summary()
            return 1
        self.surfaces_present()
        self.reproduce_scenario()
        if not self.args.skip_stress:
            self.concurrency_stress()
        return self._summary()

    def _summary(self) -> int:
        passed = sum(1 for _, ok, _ in checks if ok)
        total = len(checks)
        print(f"\n=== 探测汇总：{passed}/{total} 项通过 ===")
        if passed == total:
            print("BYTEFENCE-07 VERIFY: PASS（三面达标 + 并发零双成）")
            return 0
        failed = [name for name, ok, _ in checks if not ok]
        print("BYTEFENCE-07 VERIFY: FAIL —— " + "; ".join(failed))
        return 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:14711")
    ap.add_argument("--username", default="fence01")
    ap.add_argument("--password", default="fence01")
    ap.add_argument("--session", default="DEC-2508A")
    ap.add_argument("--timeout", type=float, default=30.0)
    ap.add_argument("--hammer", type=int, default=32, help="单区间同时对打路数")
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--intervals", type=int, default=12)
    ap.add_argument("--contenders", type=int, default=8)
    ap.add_argument("--skip-stress", action="store_true")
    args = ap.parse_args()
    return Probe(args).run()


if __name__ == "__main__":
    sys.exit(main())
