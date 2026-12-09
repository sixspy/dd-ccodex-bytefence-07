"""样本字节缓冲、解码预览与正式记录写入。"""

from backend.bytefence.clock import now_text
from backend.bytefence.codec.frame import decode_container, decode_stream
from backend.bytefence.codec.overlap_regions import has_region_declaration, submit_overlap
from backend.bytefence.db import one
from backend.bytefence.lookup import normalize_stream_id, require_session


def _load_buffer(conn, session_code: str, stream_id: str) -> bytes:
    row = one(
        conn,
        "SELECT raw_bytes FROM ingest_buffer WHERE session_code = ? AND stream_id = ?",
        (session_code, stream_id),
    )
    if row is None:
        return b""
    return bytes(row["raw_bytes"])


def _save_buffer(conn, session_code: str, stream_id: str, data: bytes) -> None:
    conn.execute(
        """
        INSERT INTO ingest_buffer (session_code, stream_id, raw_bytes, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(session_code, stream_id) DO UPDATE SET
          raw_bytes = excluded.raw_bytes,
          updated_at = excluded.updated_at
        """,
        (session_code, stream_id, data, now_text()),
    )


def _log_reject(conn, session_code: str, stream_id: str, reason: str, byte_len: int) -> None:
    conn.execute(
        """
        INSERT INTO ingest_rejects (session_code, stream_id, reason, rejected_at, byte_len)
        VALUES (?, ?, ?, ?, ?)
        """,
        (session_code, stream_id, reason, now_text(), byte_len),
    )


def _isolate(conn, session_code: str, reason: str, raw: bytes) -> int:
    preview = raw[:120].hex()
    conn.execute(
        """
        INSERT INTO isolated_drafts (session_code, reason, hex_preview, isolated_at, byte_len)
        VALUES (?, ?, ?, ?, ?)
        """,
        (session_code, reason, preview, now_text(), len(raw)),
    )
    return conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]


def _write_records(conn, session_code: str, parsed, stream_id: str) -> list[int]:
    ids: list[int] = []
    for rec in parsed.records:
        conn.execute(
            """
            INSERT INTO official_records (
              session_code, record_id, title, body, payload_json, decoded_at, container_version, official
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 1)
            """,
            (
                session_code,
                str(rec.get("record_id", f"auto-{stream_id}")),
                str(rec.get("title", "未命名记录")),
                str(rec.get("body", "")),
                __import__("json").dumps(rec, ensure_ascii=False),
                now_text(),
                parsed.version,
            ),
        )
        ids.append(conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"])
    return ids


def append_chunk(
    conn,
    session_code: str,
    stream_id: str,
    chunk: bytes,
    *,
    operator: str = "值班员",
) -> dict:
    require_session(conn, session_code)
    stream_id = normalize_stream_id(stream_id)
    merged = _load_buffer(conn, session_code, stream_id) + chunk
    oks, rejects, tail = decode_stream(merged)
    official_ids: list[int] = []
    isolate_ids: list[int] = []
    overlap_decisions: list[dict] = []
    from backend.bytefence.codec.frame import PARTIAL_REASONS

    # 含 0x0008 区间声明的帧交给切口 7 甲路径引擎：独立连接 + 进程锁跨提交，
    # 保证重叠声明只落一笔正式；必须在外层事务任何写操作之前完成委托。
    region_frames = [ok for ok in oks if has_region_declaration(ok.nodes)]
    normal_oks = [ok for ok in oks if not has_region_declaration(ok.nodes)]
    for ok in region_frames:
        verdict = submit_overlap(
            session_code,
            bytes(getattr(ok, "raw", b"") or b"").hex(),
            operator=operator,
            source="ingest-chunk",
        )
        overlap_decisions.append(
            {
                "decision": verdict.get("decision"),
                "accepted": bool(verdict.get("accepted")),
                "detail": verdict.get("detail"),
                "claim_id": verdict.get("claim_id"),
                "official_record_id": verdict.get("official_record_id"),
                "declaration": verdict.get("declaration"),
                "winner": verdict.get("winner"),
            }
        )
        if verdict.get("official_record_id"):
            official_ids.append(int(verdict["official_record_id"]))

    for reject in rejects:
        if reject.reason in PARTIAL_REASONS:
            continue
        _log_reject(conn, session_code, stream_id, reject.reason, reject.byte_len)
        if reject.reason not in ("帧前噪声",):
            isolate_ids.append(_isolate(conn, session_code, reject.reason, chunk))
    for ok in normal_oks:
        official_ids.extend(_write_records(conn, session_code, ok, stream_id))
    _save_buffer(conn, session_code, stream_id, tail)
    overlap_accepted = sum(1 for d in overlap_decisions if d["accepted"])
    overlap_rejected = sum(1 for d in overlap_decisions if d["decision"] == "overlap_rejected")
    return {
        "session_code": session_code,
        "stream_id": stream_id,
        "appended": len(chunk),
        "buffer_len": len(tail),
        "frames_ok": len(oks),
        "rejects": [{"reason": r.reason, "byte_len": r.byte_len} for r in rejects],
        "official_ids": official_ids,
        "isolated_ids": isolate_ids,
        "overlap_decisions": overlap_decisions,
        "overlap_accepted": overlap_accepted,
        "overlap_rejected": overlap_rejected,
        "complete": len(tail) == 0 and len(oks) > 0 and not rejects,
    }


def preview_bytes(conn, session_code: str, raw: bytes) -> dict:
    require_session(conn, session_code)
    from backend.bytefence.codec.frame import preview_tree

    return preview_tree(raw)


def one_shot_ingest(conn, session_code: str, raw: bytes, *, operator: str = "值班员") -> dict:
    from backend.bytefence.codec.frame import DecodeReject

    require_session(conn, session_code)
    parsed = decode_container(raw)
    if isinstance(parsed, DecodeReject):
        _log_reject(conn, session_code, "oneshot", parsed.reason, parsed.byte_len)
        draft_id = _isolate(conn, session_code, parsed.reason, raw)
        return {
            "ok": False,
            "reason": parsed.reason,
            "isolated_id": draft_id,
            "official_ids": [],
        }
    if has_region_declaration(parsed.nodes):
        verdict = submit_overlap(
            session_code, raw.hex(), operator=operator, source="ingest-oneshot"
        )
        accepted = bool(verdict.get("accepted"))
        return {
            "ok": accepted,
            "reason": None if accepted else verdict.get("detail", "区间重叠声明被拒"),
            "overlap": verdict,
            "official_ids": [verdict["official_record_id"]] if verdict.get("official_record_id") else [],
            "records": parsed.records,
            "version": parsed.version,
        }
    ids = _write_records(conn, session_code, parsed, "oneshot")
    return {"ok": True, "official_ids": ids, "records": parsed.records, "version": parsed.version}


def buffer_state(conn, session_code: str | None = None) -> list[dict]:
    if session_code:
        rows = conn.execute(
            """
            SELECT session_code, stream_id, length(raw_bytes) AS buf_len, updated_at
            FROM ingest_buffer WHERE session_code = ? AND length(raw_bytes) > 0
            ORDER BY updated_at DESC
            """,
            (session_code,),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT session_code, stream_id, length(raw_bytes) AS buf_len, updated_at
            FROM ingest_buffer WHERE length(raw_bytes) > 0
            ORDER BY updated_at DESC LIMIT 200
            """
        ).fetchall()
    return [dict(r) for r in rows]