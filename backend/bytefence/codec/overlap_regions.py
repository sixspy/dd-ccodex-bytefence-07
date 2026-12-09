"""切口 7（bytefence-07 / SMP-OVERLAP-07）：区间重叠声明禁双写正式区。

当班选定路径（单选，全程不与乙路径混用）：

**甲路径 · 先到认领（first-claim-wins）**

1. 每段区间声明是 BF02 容器内的 ``0x0008`` TLV，圈定半开字节区间 ``[start, end)``；
2. 同一解码会话内，声明按到达顺序原子认领区间：先到者 ``accepted``，其携带的业务
   记录在 ``official_records`` 净增恰好一笔（正式区最多 +1）；
3. 与已认领区间重叠的后到声明当场判负：HTTP 回包 ``accepted=false`` 并回传赢家，
   同时落 ``overlap_claims(status='rejected')`` 与 ``ingest_rejects`` 拒写痕迹——
   败方在「重叠拒写面」可见拒绝；
4. 并发对打三重防双成：
   - 进程内决策锁 ``_DECISION_LOCK`` 包住「开事务→判定→写入→提交」全过程；
   - 每个判定在 ``BEGIN IMMEDIATE`` 写事务内做重叠复检，SQLite busy_timeout 兜底；
   - ``overlap_claims`` 上 ``(session_code, interval_fingerprint) WHERE status='accepted'``
     部分唯一索引是存储层硬约束，跨进程竞态下第二个 accepted 会被 IntegrityError
     拦下并改判拒写。

乙路径（后到意图进隔离草稿、裁定后晋升且草稿不双计）本刀**不实现、不混用**。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Any

from backend.bytefence.clock import now_text
from backend.bytefence.codec.frame import (
    TAG_PAYLOAD,
    TAG_REGION,
    _collect_records,
    _parse_tlv_sequence,
    encode_container,
)
from backend.bytefence.codec.region import (
    DECL_A,
    DECL_B,
    PATH_CHOICE,
    POLICY_PATH_A,
    SCENARIO_LENGTH,
    SCENARIO_SAMPLE_CODE,
    SCENARIO_START,
    RegionDecl,
    RegionFormatError,
    encode_region_value,
    intervals_overlap,
    make_region,
    parse_bare_region,
    parse_region_value,
)
from backend.bytefence.db import session
from backend.bytefence.lookup import require_session

CUT_NO = 7
TITLE = "区间重叠声明禁双写正式区"
PATH = "/api/fence/codec/overlap-regions/block"

REJECT_REASON = "区间重叠声明被拒"
INVALID_REASON = "区间声明无法解析"

# 进程级决策锁：submit_overlap 持锁跨越整个 SQLite 事务提交，
# 保证同进程内两路抢同一区间时判定与落账串行。
_DECISION_LOCK = threading.RLock()

_HEX_STORE_LIMIT = 4000


class DeclarationParseError(ValueError):
    """声明正文里找不到可受理的区间声明。"""


@dataclass
class ParsedDeclaration:
    region: RegionDecl
    payload: dict[str, Any] | None
    shape: str
    version: int = 1


# ---------------------------------------------------------------------------
# 线格式解析
# ---------------------------------------------------------------------------

def _decode_hex(hex_body: str) -> bytes:
    text = (hex_body or "").strip().replace(" ", "").replace("\n", "").replace("\r", "")
    if text.startswith("0x") or text.startswith("0X"):
        text = text[2:]
    if not text:
        raise DeclarationParseError("hex_body 为空")
    if len(text) % 2:
        raise DeclarationParseError("十六进制位数为奇数")
    try:
        return bytes.fromhex(text)
    except ValueError as exc:
        raise DeclarationParseError("十六进制无法解析") from exc


def _walk_nodes(nodes: list, out: list) -> None:
    for node in nodes or []:
        if getattr(node, "tag", None) == TAG_REGION:
            out.append(node)
        _walk_nodes(getattr(node, "children", None), out)


def _parse_bf02_regions(raw: bytes) -> list[ParsedDeclaration]:
    version = raw[4] if len(raw) > 4 else 1
    nodes, _err, _consumed = _parse_tlv_sequence(
        raw[5:], 0, depth=0, max_depth=12, max_tlv=256, strict_crc=False
    )
    region_nodes: list = []
    _walk_nodes(nodes, region_nodes)
    if not region_nodes:
        return []
    records: list[dict[str, Any]] = []
    _collect_records(nodes, records)
    by_id = {
        str(rec.get("record_id")): rec
        for rec in records
        if isinstance(rec, dict) and rec.get("record_id") is not None
    }
    parsed: list[ParsedDeclaration] = []
    for node in region_nodes:
        try:
            region = parse_region_value(node.value)
        except RegionFormatError as exc:
            raise DeclarationParseError(f"0x0008 区间声明值非法：{exc}") from exc
        payload = by_id.get(region.declaration_id)
        if payload is None and len(region_nodes) == 1 and len(records) == 1:
            payload = records[0]
        parsed.append(ParsedDeclaration(region=region, payload=payload, shape="bf02", version=version))
    return parsed


def parse_declarations(hex_body: str, *, fields: dict[str, Any] | None = None) -> list[ParsedDeclaration]:
    """把一次投喂正文解析为一段或多段区间声明。

    支持三种正文形态：BF02 容器（内含 0x0008 TLV，可带 0x0001 业务载荷）、
    裸区间值（``>IIH`` + id 或兼容 ``>II``），以及路由层结构化字段。
    """
    if fields and fields.get("region_start") is not None:
        start = int(fields.get("region_start") or 0)
        length = int(fields.get("region_len") or 0)
        decl_id = str(fields.get("declaration_id") or f"FIELD-{start:X}-{length}")
        return [ParsedDeclaration(region=make_region(decl_id, start, length), payload=None, shape="fields")]

    raw = _decode_hex(hex_body)
    if raw[:4] == b"BF02":
        decls = _parse_bf02_regions(raw)
        if not decls:
            raise DeclarationParseError("BF02 容器内未找到 0x0008 区间声明")
        return decls

    bare = parse_bare_region(raw)
    if bare is not None:
        return [ParsedDeclaration(region=bare, payload=None, shape="bare-region")]
    raise DeclarationParseError("未找到区间声明：正文须为含 0x0008 的 BF02 容器或裸区间值")


def build_declaration_hex(
    declaration_id: str,
    start: int,
    length: int,
    record: dict[str, Any] | None = None,
    *,
    version: int = 1,
) -> str:
    """构造一段标准 SMP-OVERLAP-07 区间声明的 BF02 hex。"""
    pairs: list[tuple[int, bytes]] = [(TAG_REGION, encode_region_value(declaration_id, start, length))]
    if record is not None:
        pairs.append((TAG_PAYLOAD, json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8")))
    return encode_container(version, pairs).hex()


def canonical_scenario() -> dict[str, Any]:
    """SMP-OVERLAP-07 复现剧本：两段声明圈同一区间 [0x0C00,0x0C40)。"""
    record_a = {
        "record_id": DECL_A,
        "title": "SMP-OVERLAP-07 声明甲·先到认领",
        "body": "两段声明同圈区间 [0x0C00,0x0C40)；甲路径先到认领，正式区仅净增本笔",
        "scenario": SCENARIO_SAMPLE_CODE,
        "policy": POLICY_PATH_A,
    }
    record_b = {
        "record_id": DECL_B,
        "title": "SMP-OVERLAP-07 声明乙·重叠后到",
        "body": "与甲同圈区间；按甲路径应判负拒写，不得进入正式记录册",
        "scenario": SCENARIO_SAMPLE_CODE,
        "policy": POLICY_PATH_A,
    }
    return {
        "sample_code": SCENARIO_SAMPLE_CODE,
        "policy": POLICY_PATH_A,
        "path_choice": PATH_CHOICE,
        "decision_rule": "same-session half-open interval overlap -> earliest accepted wins, loser rejected visibly",
        "interval": {
            "start": SCENARIO_START,
            "length": SCENARIO_LENGTH,
            "end": SCENARIO_START + SCENARIO_LENGTH,
            "start_hex": "0x0C00",
            "end_hex": "0x0C40",
        },
        "declarations": [
            {
                "declaration_id": DECL_A,
                "role": "first-claim",
                "hex": build_declaration_hex(DECL_A, SCENARIO_START, SCENARIO_LENGTH, record_a),
                "record": record_a,
            },
            {
                "declaration_id": DECL_B,
                "role": "overlap-loser",
                "hex": build_declaration_hex(DECL_B, SCENARIO_START, SCENARIO_LENGTH, record_b),
                "record": record_b,
            },
        ],
    }


def has_region_declaration(nodes: list) -> bool:
    """供主投喂链判断一个解码帧是否含区间声明（含嵌套）。"""
    for node in nodes or []:
        if getattr(node, "tag", None) == TAG_REGION:
            return True
        if has_region_declaration(getattr(node, "children", None)):
            return True
    return False


# ---------------------------------------------------------------------------
# 落库与判定
# ---------------------------------------------------------------------------

def _find_overlap_winner(conn: sqlite3.Connection, session_code: str, start: int, end: int) -> sqlite3.Row | None:
    """在已 accepted 的声明里找最早的区间重叠者（半开区间，端点相接不算）。"""
    return conn.execute(
        """
        SELECT id, declaration_id, region_start, region_end, official_record_id,
               operator, created_at, interval_fingerprint
        FROM overlap_claims
        WHERE session_code = ?
          AND status = 'accepted'
          AND region_start < ? AND ? < region_end
        ORDER BY id ASC
        LIMIT 1
        """,
        (session_code, end, start),
    ).fetchone()


def _insert_claim(
    conn: sqlite3.Connection,
    *,
    session_code: str,
    parsed: ParsedDeclaration | None,
    status: str,
    decision: str,
    now: str,
    operator: str,
    source: str,
    hex_text: str,
    winner: sqlite3.Row | None = None,
    official_record_id: int | None = None,
    record_id: str = "",
    title: str = "",
    detail: str = "",
    invalid_error: str = "",
    fields_region: RegionDecl | None = None,
) -> int:
    region = fields_region or (parsed.region if parsed is not None else None)
    if region is None:
        conn.execute(
            """
            INSERT INTO overlap_claims (
              session_code, declaration_id, region_start, region_end, region_len,
              interval_fingerprint, status, decision, winner_claim_id, winner_declaration_id,
              official_record_id, record_id, title, source, operator, detail, hex_body, created_at
            ) VALUES (?, ?, 0, 0, 0, '', ?, ?, NULL, NULL, NULL, '', '', ?, ?, ?, ?, ?, ?)
            """,
            (
                session_code,
                f"INVALID-{now}",
                status,
                decision,
                source,
                operator,
                (detail or invalid_error or "区间声明无法解析")[:500],
                (hex_text or "")[:_HEX_STORE_LIMIT],
                now,
            ),
        )
    else:
        conn.execute(
            """
            INSERT INTO overlap_claims (
              session_code, declaration_id, region_start, region_end, region_len,
              interval_fingerprint, status, decision, winner_claim_id, winner_declaration_id,
              official_record_id, record_id, title, source, operator, detail, hex_body, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session_code,
                region.declaration_id,
                region.start,
                region.end,
                region.length,
                region.fingerprint,
                status,
                decision,
                winner["id"] if winner is not None else None,
                winner["declaration_id"] if winner is not None else None,
                official_record_id,
                record_id,
                title,
                source,
                operator,
                detail[:500],
                (hex_text or "")[:_HEX_STORE_LIMIT],
                now,
            ),
        )
    return int(conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"])


def _insert_reject_trace(
    conn: sqlite3.Connection, session_code: str, parsed: ParsedDeclaration, winner: sqlite3.Row, now: str
) -> None:
    conn.execute(
        """
        INSERT INTO ingest_rejects (session_code, stream_id, reason, rejected_at, byte_len)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            session_code,
            f"overlap:{parsed.shape or 'decl'}",
            REJECT_REASON,
            now,
            parsed.region.length,
        ),
    )


def _write_winner_record(
    conn: sqlite3.Connection, session_code: str, parsed: ParsedDeclaration, now: str
) -> tuple[int, str, str]:
    region = parsed.region
    if isinstance(parsed.payload, dict) and parsed.payload.get("record_id") is not None:
        payload = parsed.payload
        record_id = str(payload.get("record_id"))
        title = str(payload.get("title") or f"区间声明 {region.declaration_id}")
        body = str(payload.get("body") or "")
        payload_json = json.dumps(payload, ensure_ascii=False)
    else:
        record_id = region.declaration_id
        title = f"区间声明·{region.declaration_id}"
        body = (
            f"甲路径先到认领：区间 [{region.start}（0x{region.start:X}）, "
            f"{region.end}（0x{region.end:X}）) 共 {region.length} 字节；"
            f"声明 {region.declaration_id} 净增正式记录一笔，重叠后到声明一律拒写。"
        )
        payload = {
            "record_id": record_id,
            "title": title,
            "body": body,
            "kind": "region_declaration",
            "scenario": SCENARIO_SAMPLE_CODE if region.declaration_id.startswith(SCENARIO_SAMPLE_CODE) else "",
            "policy": POLICY_PATH_A,
            "region": region.to_dict(),
        }
        payload_json = json.dumps(payload, ensure_ascii=False)
    cur = conn.execute(
        """
        INSERT INTO official_records (
          session_code, record_id, title, body, payload_json, decoded_at, container_version, official
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 1)
        """,
        (session_code, record_id, title, body, payload_json, now, int(parsed.version or 1)),
    )
    return int(cur.lastrowid), record_id, title


def _accepted_verdict(parsed: ParsedDeclaration, claim_id: int, official_id: int, record_id: str, title: str) -> dict[str, Any]:
    r = parsed.region
    return {
        "decision": "first_claim_wins",
        "accepted": True,
        "wrote": True,
        "detail": (
            f"声明 {r.declaration_id} 认领区间 [{r.start}（0x{r.start:X}）, {r.end}（0x{r.end:X}）) "
            f"成功：正式记录册净增 1 笔（{record_id} / official#{official_id}）"
        ),
        "claim_id": claim_id,
        "official_record_id": official_id,
        "record_id": record_id,
        "title": title,
        "declaration": r.to_dict(),
        "overlap": False,
        "winner": None,
        "rejection": None,
    }


def _rejected_verdict(parsed: ParsedDeclaration, claim_id: int, winner: sqlite3.Row) -> dict[str, Any]:
    r = parsed.region
    return {
        "decision": "overlap_rejected",
        "accepted": False,
        "wrote": False,
        "detail": (
            f"声明 {r.declaration_id} 的区间 [{r.start}（0x{r.start:X}）, {r.end}（0x{r.end:X}）) "
            f"与先到声明 {winner['declaration_id']}（claim#{winner['id']}）重叠；"
            f"按甲路径当场拒写，本笔不进正式记录册，拒绝痕迹已落重叠拒写面"
        ),
        "claim_id": claim_id,
        "official_record_id": None,
        "record_id": None,
        "declaration": r.to_dict(),
        "overlap": True,
        "winner": {
            "claim_id": int(winner["id"]),
            "declaration_id": winner["declaration_id"],
            "start": int(winner["region_start"]),
            "end": int(winner["region_end"]),
            "official_record_id": winner["official_record_id"],
            "operator": winner["operator"],
            "created_at": winner["created_at"],
        },
        "rejection": {
            "reason": REJECT_REASON,
            "rule": POLICY_PATH_A,
            "visible": True,
            "trace": "overlap_claims.status=rejected + ingest_rejects",
        },
    }


def _invalid_verdict(claim_id: int, error: str) -> dict[str, Any]:
    return {
        "decision": "invalid_declaration",
        "accepted": False,
        "wrote": False,
        "detail": f"区间声明无法受理：{error}",
        "error": error,
        "claim_id": claim_id,
        "official_record_id": None,
        "record_id": None,
        "declaration": None,
        "overlap": False,
        "winner": None,
        "rejection": {"reason": INVALID_REASON, "rule": POLICY_PATH_A, "visible": True, "trace": "overlap_claims.status=invalid"},
    }


def _decide_one(
    conn: sqlite3.Connection,
    parsed: ParsedDeclaration,
    *,
    session_code: str,
    operator: str,
    source: str,
    hex_text: str,
    now: str,
) -> dict[str, Any]:
    region = parsed.region
    winner = _find_overlap_winner(conn, session_code, region.start, region.end)
    if winner is not None:
        claim_id = _insert_claim(
            conn,
            session_code=session_code,
            parsed=parsed,
            status="rejected",
            decision="overlap_rejected",
            now=now,
            operator=operator,
            source=source,
            hex_text=hex_text,
            winner=winner,
            detail=f"与 claim#{winner['id']} 声明 {winner['declaration_id']} 区间重叠，甲路径判负拒写",
        )
        _insert_reject_trace(conn, session_code, parsed, winner, now)
        return _rejected_verdict(parsed, claim_id, winner)

    try:
        claim_id = _insert_claim(
            conn,
            session_code=session_code,
            parsed=parsed,
            status="accepted",
            decision="first_claim_wins",
            now=now,
            operator=operator,
            source=source,
            hex_text=hex_text,
            detail="区间首次认领成功，甲路径先到先得",
        )
    except sqlite3.IntegrityError:
        # 跨进程/跨连接竞态：部分唯一索引挡住同一指纹的第二个 accepted。
        winner = _find_overlap_winner(conn, session_code, region.start, region.end)
        if winner is None:
            raise
        claim_id = _insert_claim(
            conn,
            session_code=session_code,
            parsed=parsed,
            status="rejected",
            decision="overlap_rejected",
            now=now,
            operator=operator,
            source=source,
            hex_text=hex_text,
            winner=winner,
            detail=f"唯一索引竞态兜底：与 claim#{winner['id']} 同区间，改判拒写",
        )
        _insert_reject_trace(conn, session_code, parsed, winner, now)
        return _rejected_verdict(parsed, claim_id, winner)

    official_id, record_id, title = _write_winner_record(conn, session_code, parsed, now)
    conn.execute(
        "UPDATE overlap_claims SET official_record_id = ?, record_id = ?, title = ? WHERE id = ?",
        (official_id, record_id, title, claim_id),
    )
    return _accepted_verdict(parsed, claim_id, official_id, record_id, title)


# ---------------------------------------------------------------------------
# 看板 / 齐套指示面
# ---------------------------------------------------------------------------

def detect_double_writes(conn: sqlite3.Connection, session_code: str | None = None) -> list[dict[str, Any]]:
    """独立复检：同一会话内任意两条 accepted 声明区间重叠即「双成脏账」。"""
    sql = (
        "SELECT id, session_code, declaration_id, region_start, region_end, interval_fingerprint "
        "FROM overlap_claims WHERE status = 'accepted'"
    )
    params: tuple = ()
    if session_code:
        sql += " AND session_code = ?"
        params = (session_code,)
    rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    by_session: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_session.setdefault(row["session_code"], []).append(row)
    groups: list[dict[str, Any]] = []
    for sess, items in by_session.items():
        for i in range(len(items)):
            for j in range(i + 1, len(items)):
                a, b = items[i], items[j]
                if intervals_overlap(a["region_start"], a["region_end"], b["region_start"], b["region_end"]):
                    groups.append(
                        {
                            "session_code": sess,
                            "claim_ids": [a["id"], b["id"]],
                            "declaration_ids": [a["declaration_id"], b["declaration_id"]],
                            "intervals": [
                                [a["region_start"], a["region_end"]],
                                [b["region_start"], b["region_end"]],
                            ],
                        }
                    )
    return groups


def overlap_health(conn: sqlite3.Connection, session_code: str | None = None) -> dict[str, Any]:
    where_parts: list[str] = []
    params: list[Any] = []
    if session_code:
        where_parts.append("session_code = ?")
        params.append(session_code)
    where_sql = (" WHERE " + " AND ".join(where_parts)) if where_parts else ""

    status_rows = conn.execute(
        f"SELECT status, COUNT(*) AS c FROM overlap_claims{where_sql} GROUP BY status", params
    ).fetchall()
    counts = {r["status"]: int(r["c"] or 0) for r in status_rows}
    overlap_conflicts = conn.execute(
        f"SELECT COUNT(*) AS c FROM overlap_claims{where_sql}{' AND ' if where_parts else ' WHERE '}decision = 'overlap_rejected'",
        [*params],
    ).fetchone()["c"]
    violations = detect_double_writes(conn, session_code)
    violation_count = len(violations)

    if violation_count:
        kit_state, kit_label = "red", "双成脏账·齐套灯禁绿"
        reasons = [f"检出 {violation_count} 组 accepted 重叠声明（双写正式区）"]
    elif int(overlap_conflicts or 0) > 0:
        kit_state, kit_label = "amber", "重叠已拦截·败方拒绝留痕"
        reasons = [f"累计 {int(overlap_conflicts)} 起区间重叠声明被甲路径拒写，正式册零双成"]
    else:
        kit_state, kit_label = "green", "无重叠冲突·区间认领齐套"
        reasons = ["尚无重叠声明冲突，正式区每区间至多一笔"]

    return {
        "policy": POLICY_PATH_A,
        "path_choice": PATH_CHOICE,
        "scope": session_code or "all",
        "summary": {
            "total": sum(counts.values()),
            "accepted": counts.get("accepted", 0),
            "rejected": counts.get("rejected", 0),
            "invalid": counts.get("invalid", 0),
            "overlap_conflicts": int(overlap_conflicts or 0),
            "double_write_violations": violation_count,
            "guard_ok": violation_count == 0,
        },
        "kit": {
            "state": kit_state,
            "label": kit_label,
            "green": kit_state == "green",
            "reasons": reasons,
        },
        "violation_groups": violations,
    }


def overlap_board(conn: sqlite3.Connection, session_code: str | None = None, limit: int = 200) -> dict[str, Any]:
    health = overlap_health(conn, session_code)
    if session_code:
        rows = conn.execute(
            """
            SELECT id, session_code, declaration_id, region_start, region_end, region_len,
                   interval_fingerprint, status, decision, winner_claim_id, winner_declaration_id,
                   official_record_id, record_id, title, source, operator, detail, created_at
            FROM overlap_claims WHERE session_code = ? ORDER BY id DESC LIMIT ?
            """,
            (session_code, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT id, session_code, declaration_id, region_start, region_end, region_len,
                   interval_fingerprint, status, decision, winner_claim_id, winner_declaration_id,
                   official_record_id, record_id, title, source, operator, detail, created_at
            FROM overlap_claims ORDER BY id DESC LIMIT ?
            """,
            (limit,),
        ).fetchall()
    claims: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["interval_text"] = (
            f"[{item['region_start']}（0x{int(item['region_start']):04X}）, "
            f"{item['region_end']}（0x{int(item['region_end']):04X}）)"
            if item["region_start"] or item["region_end"]
            else "—"
        )
        claims.append(item)
    return {**health, "claims": claims}


# ---------------------------------------------------------------------------
# 切口入口（conn 级核心 + 持锁服务入口）
# ---------------------------------------------------------------------------

def block_overlap(
    conn: sqlite3.Connection,
    session_code: str,
    hex_body: str,
    *,
    operator: str,
    source: str = "cut-block",
    fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """切口 7 的 conn 级判定核心。调用方负责事务提交（routes 的 session() CM）。"""
    require_session(conn, session_code)
    now = now_text()

    try:
        parsed_list = parse_declarations(hex_body, fields=fields)
    except DeclarationParseError as exc:
        conn.execute("BEGIN IMMEDIATE")
        claim_id = _insert_claim(
            conn,
            session_code=session_code,
            parsed=None,
            status="invalid",
            decision="invalid_declaration",
            now=now,
            operator=operator,
            source=source,
            hex_text=hex_body or "",
            detail=str(exc),
            invalid_error=str(exc),
        )
        health = overlap_health(conn, session_code)
        return {
            "pending": False,
            "cut": CUT_NO,
            "title": TITLE,
            "policy": POLICY_PATH_A,
            "path_choice": PATH_CHOICE,
            "session_code": session_code,
            "operator": operator,
            "source": source,
            "detail": _invalid_verdict(claim_id, str(exc))["detail"],
            "wrote": False,
            "decisions": [_invalid_verdict(claim_id, str(exc))],
            "board": health,
            **_invalid_verdict(claim_id, str(exc)),
        }

    conn.execute("BEGIN IMMEDIATE")
    hex_text = hex_body or ""
    decisions = [
        _decide_one(
            conn,
            parsed,
            session_code=session_code,
            operator=operator,
            source=source,
            hex_text=hex_text,
            now=now,
        )
        for parsed in parsed_list
    ]
    health = overlap_health(conn, session_code)
    primary = decisions[0]
    return {
        "pending": False,
        "cut": CUT_NO,
        "title": TITLE,
        "policy": POLICY_PATH_A,
        "path_choice": PATH_CHOICE,
        "session_code": session_code,
        "operator": operator,
        "source": source,
        "detail": primary["detail"],
        "wrote": bool(primary["wrote"]),
        "decisions": decisions,
        "board": health,
        **primary,
    }


def submit_overlap(
    session_code: str,
    hex_body: str = "",
    *,
    operator: str = "值班员",
    source: str = "cut-block",
    fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """服务入口：进程锁跨事务持有，自带连接与提交。供路由、压测线程、主投喂链复用。"""
    with _DECISION_LOCK:
        with session() as conn:
            return block_overlap(
                conn,
                session_code,
                hex_body,
                operator=operator,
                source=source,
                fields=fields,
            )


def run_canonical_scenario(session_code: str, *, operator: str = "甲台值班员") -> dict[str, Any]:
    """一键复现 SMP-OVERLAP-07：记录基线 → 甲先到 → 乙重叠 → 三面复检。"""
    spec = canonical_scenario()
    with session() as conn:
        baseline = int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM official_records WHERE session_code = ?", (session_code,)
            ).fetchone()["c"]
        )
    verdict_a = submit_overlap(
        session_code, spec["declarations"][0]["hex"], operator=operator, source="scenario-run"
    )
    verdict_b = submit_overlap(
        session_code, spec["declarations"][1]["hex"], operator=operator, source="scenario-run"
    )
    with session() as conn:
        after = int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM official_records WHERE session_code = ?", (session_code,)
            ).fetchone()["c"]
        )
        board = overlap_board(conn, session_code)
    net_added = after - baseline
    ok = (
        bool(verdict_a.get("accepted"))
        and verdict_b.get("accepted") is False
        and verdict_b.get("decision") == "overlap_rejected"
        and net_added == 1
        and board["summary"]["double_write_violations"] == 0
    )
    return {
        "sample_code": SCENARIO_SAMPLE_CODE,
        "policy": POLICY_PATH_A,
        "path_choice": PATH_CHOICE,
        "session_code": session_code,
        "baseline_official_count": baseline,
        "after_official_count": after,
        "net_added": net_added,
        "ok": ok,
        "verdicts": [verdict_a, verdict_b],
        "board": board,
    }


# ---------------------------------------------------------------------------
# 第二轴：持续并发对打压测（真实线程 + 真实 SQLite，零双成硬断言）
# ---------------------------------------------------------------------------

def run_overlap_stress(
    session_code: str,
    *,
    intervals: int = 12,
    contenders: int = 8,
    operator: str = "乙台压测员",
) -> dict[str, Any]:
    """对 K 个互不相同的区间各放 C 路并发声明抢同一区间。

    每个区间必须恰好 1 笔 accepted、C-1 笔 overlap_rejected；全程不得有异常/超时。
    每个压测波次使用全新随机区间基址，可对同一库反复执行而不与历史波次串扰。
    """
    intervals = max(1, min(64, int(intervals)))
    contenders = max(2, min(32, int(contenders)))
    run_tag = uuid.uuid4().hex[:10]
    raw_base = int(uuid.uuid4().hex[:8], 16) % 0x7F000000
    base = (raw_base // 0x10000) * 0x10000 + 0x10000

    tasks: list[dict[str, Any]] = []
    for k in range(intervals):
        start = base + k * 0x1000
        for w in range(contenders):
            decl_id = f"STRESS-{run_tag}-K{k:02d}-W{w:02d}"
            tasks.append(
                {
                    "interval_key": k,
                    "worker": w,
                    "declaration_id": decl_id,
                    "start": start,
                    "hex": build_declaration_hex(decl_id, start, SCENARIO_LENGTH),
                }
            )

    results: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    started = time.perf_counter()
    max_workers = min(32, len(tasks))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        future_map = {
            pool.submit(
                submit_overlap,
                session_code,
                task["hex"],
                operator=operator,
                source="stress",
            ): task
            for task in tasks
        }
        for future in as_completed(future_map):
            task = future_map[future]
            try:
                verdict = future.result(timeout=60)
            except Exception as exc:  # noqa: BLE001 - 压测要把任何崩溃记为失败而非中断
                errors.append(
                    {
                        "declaration_id": task["declaration_id"],
                        "interval_key": task["interval_key"],
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
                continue
            results.append(
                {
                    "interval_key": task["interval_key"],
                    "worker": task["worker"],
                    "declaration_id": task["declaration_id"],
                    "accepted": bool(verdict.get("accepted")),
                    "decision": verdict.get("decision"),
                    "claim_id": verdict.get("claim_id"),
                }
            )
    elapsed_ms = round((time.perf_counter() - started) * 1000, 1)

    per_interval: dict[int, list[dict[str, Any]]] = {}
    for item in results:
        per_interval.setdefault(item["interval_key"], []).append(item)
    bad_intervals: list[int] = []
    accepted_total = 0
    rejected_total = 0
    for k in range(intervals):
        items = per_interval.get(k, [])
        winners = [item for item in items if item["accepted"]]
        accepted_total += len(winners)
        rejected_total += sum(1 for item in items if item["decision"] == "overlap_rejected")
        if len(winners) != 1:
            bad_intervals.append(k)

    with session() as conn:
        health = overlap_health(conn, session_code)

    ok = (
        not errors
        and not bad_intervals
        and accepted_total == intervals
        and rejected_total == intervals * (contenders - 1)
        and health["summary"]["double_write_violations"] == 0
    )
    return {
        "ok": ok,
        "run_tag": run_tag,
        "session_code": session_code,
        "policy": POLICY_PATH_A,
        "intervals": intervals,
        "contenders_per_interval": contenders,
        "total_submissions": len(tasks),
        "completed": len(results),
        "accepted_total": accepted_total,
        "rejected_total": rejected_total,
        "error_count": len(errors),
        "errors": errors[:10],
        "intervals_with_exactly_one_winner": intervals - len(bad_intervals),
        "bad_intervals": bad_intervals,
        "elapsed_ms": elapsed_ms,
        "throughput_per_s": round(len(tasks) / max(0.001, elapsed_ms / 1000.0), 1),
        "guard": health["summary"],
        "kit": health["kit"],
    }
