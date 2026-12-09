"""bytefence-07 / SMP-OVERLAP-07：区间重叠声明禁双写正式区（当班选定甲路径）。

覆盖：
- 剧本 A/B 两段同区间声明：正式区基线 +1、败方可见拒绝、三面达标；
- 部分重叠 / 不相交区间的判定边界；
- 主投喂链（chunk / oneshot）同样受甲路径约束；
- 齐套指示面在双成脏账存在时必须亮红（不得假绿）；
- 真实线程并发对打：进程锁路径与裸 DB 事务竞态路径都零双成、无异常。
"""

import os
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from backend.bytefence.codec.overlap_regions import (
    block_overlap,
    build_declaration_hex,
    canonical_scenario,
    overlap_board,
    run_overlap_stress,
    submit_overlap,
)
from backend.bytefence.codec.region import DECL_A, DECL_B, SCENARIO_LENGTH, SCENARIO_START
from backend.bytefence.db import session

SESSION = "DEC-2508A"
STRESS_SESSION = "DEC-2508B"


def _baseline_records(client, headers, session_code=SESSION):
    return client.get(f"/api/fence/records?session_code={session_code}", headers=headers).json()


def test_sample_catalog_registers_smp_overlap_07(authed):
    client, headers = authed
    samples = client.get("/api/fence/samples", headers=headers).json()
    hit = [s for s in samples if s["sample_code"] == "SMP-OVERLAP-07"]
    assert len(hit) == 1
    assert hit[0]["kind"] == "overlap"
    assert hit[0]["hex_preview"]  # 目录里带可投喂的声明 A 紧凑 hex


def test_smp_overlap_07_path_a_single_formal_and_visible_loser(authed):
    client, headers = authed
    baseline = _baseline_records(client, headers)
    baseline_count = len(baseline)

    spec = client.get("/api/fence/codec/overlap-regions/scenario", headers=headers).json()
    assert spec["sample_code"] == "SMP-OVERLAP-07"
    assert spec["path_choice"] == "A"
    assert spec["policy"] == "A-first-claim-wins"
    assert spec["interval"]["start"] == SCENARIO_START
    assert spec["interval"]["length"] == SCENARIO_LENGTH

    # 甲声明（先到）：认领成功，正式区净增一笔
    ra = client.post(
        "/api/fence/codec/overlap-regions/block",
        headers=headers,
        json={"session_code": SESSION, "hex_body": spec["declarations"][0]["hex"]},
    )
    assert ra.status_code == 200, ra.text
    va = ra.json()
    assert va["pending"] is False
    assert va["path_choice"] == "A"  # 单选语义，不与乙路径混用
    assert va["accepted"] is True
    assert va["decision"] == "first_claim_wins"
    assert va["wrote"] is True
    assert va["official_record_id"] is not None

    # 乙声明（同区间后到）：必须可见拒绝，且不进正式册
    rb = client.post(
        "/api/fence/codec/overlap-regions/block",
        headers=headers,
        json={"session_code": SESSION, "hex_body": spec["declarations"][1]["hex"]},
    )
    assert rb.status_code == 200, rb.text
    vb = rb.json()
    assert vb["accepted"] is False
    assert vb["wrote"] is False
    assert vb["decision"] == "overlap_rejected"
    assert vb["overlap"] is True
    assert vb["winner"]["declaration_id"] == DECL_A
    assert vb["winner"]["claim_id"] == va["claim_id"]
    assert vb["rejection"]["visible"] is True
    assert "拒" in vb["detail"]

    # 正式记录册：相对已知基线恰好 +1，只有 A 的记录，没有 B 的双胞胎
    after = _baseline_records(client, headers)
    assert len(after) == baseline_count + 1
    record_ids = [r["record_id"] for r in after]
    assert DECL_A in record_ids
    assert DECL_B not in record_ids
    new_row = next(r for r in after if r["record_id"] == DECL_A)
    assert new_row["official"] == 1

    # 会话摘要：拒收计数 +1（败方拒绝在拒写面有持久痕迹）
    summary = client.get(f"/api/fence/sessions/{SESSION}/summary", headers=headers).json()
    assert summary["official_count"] == baseline_count + 1
    assert summary["reject_count"] >= 2  # 种子 1 条 + 重叠拒写 1 条

    # 重叠拒写面看板：1 accepted / 1 rejected / 0 双成
    board = client.get(
        f"/api/fence/codec/overlap-regions/board?session_code={SESSION}", headers=headers
    ).json()
    assert board["summary"]["accepted"] == 1
    assert board["summary"]["rejected"] == 1
    assert board["summary"]["overlap_conflicts"] == 1
    assert board["summary"]["double_write_violations"] == 0
    assert board["summary"]["guard_ok"] is True
    statuses = {c["declaration_id"]: c["status"] for c in board["claims"]}
    assert statuses[DECL_A] == "accepted"
    assert statuses[DECL_B] == "rejected"

    # 齐套指示面：发生过拦截冲突 -> 琥珀灯，且绝不报双成绿
    perf = client.get("/api/fence/perf/snapshot", headers=headers).json()
    assert perf["overlap_guard"]["double_write_violations"] == 0
    assert perf["kit"]["state"] == "amber"
    assert perf["kit"]["green"] is False


def test_partial_overlap_rejected_but_disjoint_accepted(authed):
    client, headers = authed
    before = len(_baseline_records(client, headers))

    def post(decl_id, start, length):
        hex_body = build_declaration_hex(
            decl_id, start, length, {"record_id": decl_id, "title": decl_id, "body": "边界用例"}
        )
        return client.post(
            "/api/fence/codec/overlap-regions/block",
            headers=headers,
            json={"session_code": SESSION, "hex_body": hex_body},
        ).json()

    v1 = post("OVL-PART-1", 100, 200)   # [100,300)
    v2 = post("OVL-PART-2", 250, 100)   # [250,350) 部分重叠
    v3 = post("OVL-DISJ-3", 400, 50)    # [400,450) 不相交；端点相接 [300,400) 也不算重叠

    assert v1["accepted"] is True
    assert v2["accepted"] is False and v2["decision"] == "overlap_rejected"
    assert v2["winner"]["declaration_id"] == "OVL-PART-1"
    assert v3["accepted"] is True

    after = _baseline_records(client, headers)
    assert len(after) == before + 2
    ids = {r["record_id"] for r in after}
    assert {"OVL-PART-1", "OVL-DISJ-3"} <= ids
    assert "OVL-PART-2" not in ids


def test_structured_fields_entry(authed):
    client, headers = authed
    resp = client.post(
        "/api/fence/codec/overlap-regions/block",
        headers=headers,
        json={
            "session_code": SESSION,
            "hex_body": "",
            "declaration_id": "OVL-FIELD-1",
            "region_start": 0x5000,
            "region_len": 32,
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["accepted"] is True
    assert data["declaration"]["start"] == 0x5000
    assert data["declaration"]["end"] == 0x5020


def test_ingest_chunk_chain_enforces_overlap(authed):
    client, headers = authed
    stream_id = "overlap-chain-pytest"
    spec = canonical_scenario()
    for leg in spec["declarations"]:
        resp = client.post(
            "/api/fence/ingest/chunk",
            headers=headers,
            json={
                "session_code": SESSION,
                "stream_id": stream_id,
                "body": leg["hex"],
                "encoding": "hex",
            },
        )
        assert resp.status_code == 200, resp.text
        result = resp.json()
        assert result["overlap_decisions"], resp.text
    second = client.post(
        "/api/fence/ingest/chunk",
        headers=headers,
        json={
            "session_code": SESSION,
            "stream_id": stream_id + "-b",
            "body": spec["declarations"][1]["hex"],
            "encoding": "hex",
        },
    ).json()
    # 上面第二轮的 B 与第一轮 A 同库同会话同区间 -> 必拒
    b_decision = second["overlap_decisions"][0]
    assert b_decision["accepted"] is False
    assert b_decision["decision"] == "overlap_rejected"

    records = _baseline_records(client, headers)
    ids = [r["record_id"] for r in records]
    assert ids.count(DECL_A) == 1
    assert DECL_B not in ids


def test_oneshot_chain_rejects_loser(authed):
    client, headers = authed
    spec = canonical_scenario()
    ra = client.post(
        "/api/fence/ingest/oneshot",
        headers=headers,
        json={"session_code": SESSION, "body": spec["declarations"][0]["hex"], "encoding": "hex"},
    ).json()
    assert ra["ok"] is True and ra["official_ids"]
    rb = client.post(
        "/api/fence/ingest/oneshot",
        headers=headers,
        json={"session_code": SESSION, "body": spec["declarations"][1]["hex"], "encoding": "hex"},
    ).json()
    assert rb["ok"] is False
    assert "重叠" in rb["reason"]
    assert rb["overlap"]["decision"] == "overlap_rejected"


def test_kit_light_turns_red_on_double_write(authed):
    """齐套指示面不得硬编码绿：若库中真出现两组 accepted 重叠（脏账），灯必须红。"""
    client, headers = authed
    now = "2026-12-09T10:00:00Z"
    with session() as conn:
        for decl_id, start in (("DIRTY-TWIN-1", 0x9000), ("DIRTY-TWIN-2", 0x9010)):
            conn.execute(
                """
                INSERT INTO overlap_claims (
                  session_code, declaration_id, region_start, region_end, region_len,
                  interval_fingerprint, status, decision, source, operator, detail, hex_body, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'accepted', 'first_claim_wins', 'test-dirty',
                          'pytest', '人为注入双成脏账', '', ?)
                """,
                (SESSION, decl_id, start, start + 64, 64, f"dirty-fp-{decl_id}", now),
            )
        board = overlap_board(conn, SESSION)
    assert board["summary"]["double_write_violations"] >= 1
    assert board["kit"]["state"] == "red"

    perf = client.get("/api/fence/perf/snapshot", headers=headers).json()
    assert perf["kit_state"] == "red"
    assert perf["kit"]["green"] is False


def test_scenario_run_endpoint_reports_baseline_and_single_add(authed):
    client, headers = authed
    resp = client.post(
        "/api/fence/codec/overlap-regions/scenario/run",
        headers=headers,
        json={"session_code": SESSION},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["ok"] is True
    assert data["baseline_official_count"] == 1  # 种子 REC-SEED-01
    assert data["net_added"] == 1
    assert data["after_official_count"] == 2


def test_concurrent_same_interval_through_service_lock(client):
    """24 路真实线程抢同一区间：恰好 1 笔 accepted，其余可见拒写，零异常。"""
    db_path = os.environ["BYTEFENCE_DB"]
    assert os.path.exists(db_path)
    hex_body = build_declaration_hex("RACE-LOCK-00", SCENARIO_START, SCENARIO_LENGTH)
    outcomes: list[dict] = []
    errors: list[Exception] = []
    barrier = threading.Barrier(24)

    def worker(idx: int) -> None:
        try:
            barrier.wait(timeout=10)
            verdict = submit_overlap(
                SESSION,
                build_declaration_hex(f"RACE-LOCK-{idx:02d}", SCENARIO_START, SCENARIO_LENGTH),
                operator=f"压测线程{idx}",
                source="pytest-race-lock",
            )
            outcomes.append({"idx": idx, "accepted": verdict["accepted"], "decision": verdict["decision"]})
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    with ThreadPoolExecutor(max_workers=24) as pool:
        list(pool.map(worker, range(24)))

    assert not errors, errors
    winners = [o for o in outcomes if o["accepted"]]
    losers = [o for o in outcomes if o["decision"] == "overlap_rejected"]
    assert len(winners) == 1
    assert len(losers) == 23
    with session() as conn:
        health = overlap_board(conn, SESSION)["summary"]
    assert health["double_write_violations"] == 0


def test_concurrent_db_layer_race_without_process_lock(client):
    """绕过进程锁、各线程独立连接直走 block_overlap + BEGIN IMMEDIATE：存储层仍零双成。"""
    outcomes: list[bool] = []
    errors: list[Exception] = []
    barrier = threading.Barrier(16)
    base_start = 0x7000

    def worker(idx: int) -> None:
        try:
            barrier.wait(timeout=10)
            hex_body = build_declaration_hex(f"RACE-DB-{idx:02d}", base_start, 128)
            with session() as conn:
                verdict = block_overlap(
                    conn,
                    SESSION,
                    hex_body,
                    operator=f"db-race-{idx}",
                    source="pytest-race-db",
                )
            outcomes.append(bool(verdict["accepted"]))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(worker, range(16)))

    assert not errors, [repr(e) for e in errors]
    assert sum(outcomes) == 1
    with session() as conn:
        board = overlap_board(conn, SESSION)
    assert board["summary"]["double_write_violations"] == 0


def test_run_overlap_stress_many_intervals_zero_double_success(client):
    """第二轴：16 个区间 × 8 路对打 = 128 次并发投喂，每区间恰一胜、全程无错误。"""
    report = run_overlap_stress(
        STRESS_SESSION,
        intervals=16,
        contenders=8,
        operator="pytest-压测员",
    )
    assert report["ok"] is True, report
    assert report["error_count"] == 0
    assert report["errors"] == []
    assert report["accepted_total"] == 16
    assert report["rejected_total"] == 16 * 7
    assert report["bad_intervals"] == []
    assert report["intervals_with_exactly_one_winner"] == 16
    assert report["guard"]["double_write_violations"] == 0
    assert report["elapsed_ms"] > 0
