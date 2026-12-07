"""值判定工具。

空值口径（与前端习惯对齐，但绝不沿用 JS 的 falsy 语义）：

| 值            | 是否算空 |
|---------------|----------|
| None          | 空       |
| 缺失该键      | 空（由调用方处理） |
| ""            | 空       |
| "   "（纯空白）| 空       |
| 0 / 0.0 / Decimal(0) | **不空**（金额 0 是合法值） |
| False         | **不空** |
| [] / {}       | **不空**（由具体业务判断） |

特别注意 0 与 False：前端 `if (!x)` 会把它们判成空，
后端若照抄该逻辑，会出现「传了 0 却说不为空」的困惑。
"""

from __future__ import annotations

from typing import Any


def is_empty(value: Any) -> bool:
    """判断一个字段值是否算「为空」。"""
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() == ""
    # 0、False、空列表都视为有值，交由业务与数据库约束处理
    return False


def missing_required(
    data: dict[str, Any], required: list[str], provided_elsewhere: set[str] | None = None
) -> list[str]:
    """返回 required 中「数据里缺失或为空」的列。

    provided_elsewhere：由自动填等方式补上的列，视为已提供。
    """
    covered = provided_elsewhere or set()
    missing: list[str] = []
    for col in required:
        if col in covered:
            continue
        if col not in data:
            missing.append(col)
            continue
        if is_empty(data[col]):
            missing.append(col)
    return missing


def empty_in_update(data: dict[str, Any], required: list[str]) -> list[str]:
    """更新时只检查本次传了的列，返回其中值为空的。"""
    empty: list[str] = []
    for col in required:
        if col in data and is_empty(data[col]):
            empty.append(col)
    return empty
