"""切口 7（bytefence-07 / SMP-OVERLAP-07）区间声明线格式。

一段「区间声明」是 BF02 容器内的 ``0x0008`` TLV，其 value 为：

    u32 start (BE) · u32 length (BE) · u16 id_len (BE) · declaration_id UTF-8

区间按半开字节区间 ``[start, start + length)`` 解释；两段声明只要
``max(start) < min(end)`` 即判定重叠（完全相同的区间当然重叠）。

本模块只负责编解码与重叠判定，不含任何写库策略；认领/拒写策略在
``backend.bytefence.codec.overlap_regions``（当班选定甲路径：先到认领）。
"""

from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass
from typing import Any

REGION_TAG = 0x0008

# SMP-OVERLAP-07 复现条件的固定区间：[0x0C00, 0x0C40)，长度 64。
SCENARIO_SAMPLE_CODE = "SMP-OVERLAP-07"
SCENARIO_START = 0x0C00
SCENARIO_LENGTH = 0x0040
SCENARIO_END = SCENARIO_START + SCENARIO_LENGTH
DECL_A = "SMP-OVERLAP-07-A"
DECL_B = "SMP-OVERLAP-07-B"

POLICY_PATH_A = "A-first-claim-wins"
PATH_CHOICE = "A"


class RegionFormatError(ValueError):
    """区间声明线格式无法解析。"""


@dataclass(frozen=True)
class RegionDecl:
    declaration_id: str
    start: int
    length: int
    end: int
    fingerprint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "declaration_id": self.declaration_id,
            "start": self.start,
            "length": self.length,
            "end": self.end,
            "start_hex": f"0x{self.start:04X}",
            "end_hex": f"0x{self.end:04X}",
            "fingerprint": self.fingerprint,
        }


def interval_fingerprint(start: int, end: int) -> str:
    """同一半开区间的稳定指纹（用于存储层唯一约束兜底）。"""
    digest = hashlib.sha1(f"bf02-region-v1:{start}:{end}".encode("utf-8")).hexdigest()
    return digest[:16]


def make_region(declaration_id: str, start: int, length: int) -> RegionDecl:
    if not isinstance(declaration_id, str) or not declaration_id.strip():
        raise RegionFormatError("声明编号不能为空")
    if not (0 <= start <= 0xFFFFFFFF and 0 <= length <= 0xFFFFFFFF):
        raise RegionFormatError("区间起点与长度须为 u32 范围")
    end = start + length
    if end > 0xFFFFFFFF + 0xFFFFFFFF:
        raise RegionFormatError("区间终点溢出")
    return RegionDecl(
        declaration_id=declaration_id.strip(),
        start=start,
        length=length,
        end=end,
        fingerprint=interval_fingerprint(start, end),
    )


def encode_region_value(declaration_id: str, start: int, length: int) -> bytes:
    decl = make_region(declaration_id, start, length)
    pid = decl.declaration_id.encode("utf-8")
    if len(pid) > 0xFFFF:
        raise RegionFormatError("声明编号过长（u16）")
    return struct.pack(">IIH", decl.start, decl.length, len(pid)) + pid


def parse_region_value(value: bytes) -> RegionDecl:
    """解析 0x0008 TLV 的 value；兼容只有 ``u32 start + u32 length`` 的裸 8 字节形态。"""
    if value is None or len(value) < 8:
        raise RegionFormatError("区间声明值过短")
    start, length = struct.unpack(">II", value[:8])
    rest = value[8:]
    if not rest:
        return make_region(f"REG-{interval_fingerprint(start, start + length)[:8]}", start, length)
    if len(rest) >= 2:
        id_len = struct.unpack(">H", rest[:2])[0]
        if id_len == len(rest) - 2:
            try:
                decl_id = rest[2:].decode("utf-8")
            except UnicodeDecodeError as exc:
                raise RegionFormatError("声明编号非 UTF-8") from exc
            if decl_id.strip():
                return make_region(decl_id, start, length)
    # 兜底：把剩余字节整体当作声明编号（容忍无 u16 长度前缀的写法）
    try:
        decl_id = rest.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RegionFormatError("区间声明编号无法解码") from exc
    return make_region(decl_id or f"REG-{interval_fingerprint(start, start + length)[:8]}", start, length)


def parse_bare_region(raw: bytes) -> RegionDecl | None:
    """尝试把整段字节当作裸区间声明；不像则返回 None。"""
    if not raw or len(raw) < 8:
        return None
    try:
        return parse_region_value(raw)
    except RegionFormatError:
        return None


def intervals_overlap(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    """半开区间重叠判定：端点相接（如 [0,4) 与 [4,8)）不算重叠。"""
    return a_start < b_end and b_start < a_end
