# -*- coding: utf-8 -*-
"""空值安全的逐列判重：替代把 NULL 交给 SQL 去比较。

问题背景：
    防重键里只要有一列是 NULL，MySQL / SQL Server 的唯一索引就不再约束
    （NULL 互不冲突），而数据库里的 ``NULL = NULL`` 恒为 false。
    结果是「空列的行」重复插入多少次都不会被判重拦住。

做法：
    1. 先用防重键里的**非空列**去库里圈出候选行（有索引时走索引，快）；
    2. 再在 Python 里**逐列比较**，空值与空值视为相等（null == "" == None）；
    3. 全部列都相同才算重复。
"""

from __future__ import annotations

import re
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any, Iterable

__all__ = ["Equal", "values_equal", "is_empty_key_value", "best_candidate"]

# 纯数字串：可带正负号与小数点，不允许千分位/货币符号/日期分隔符
_NUMERIC_RE = re.compile(r"^[+-]?\d+(\.\d+)?$")


def is_empty_key_value(value: Any) -> bool:
    """防重键上的值是否算「空」。

    数值 0、布尔 False 都**不算空**——它们是合法值，且能与 SQL 等值比较。
    """
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() == ""
    return False


def _to_decimal(value: Any) -> Decimal | None:
    """把值转成 Decimal；转换不了返回 None。用于数值列的跨类型比较。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (int, float)):
        try:
            return Decimal(str(value))
        except Exception:  # noqa: BLE001
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return Decimal(text)
        except Exception:  # noqa: BLE001
            return None
    return None


def _norm(value: Any) -> Any:
    """把值规整成可比较的形态。

    - 空值（None / "" / 纯空白）统一成 ``None``；
    - 字符串去掉首尾空白；
    - **能转成数值的字符串转成 Decimal**：库里读出的金额是 Decimal，
      前端传的是 ``"2.4000"`` 这样的字符串，不归一会导致漏判重复；
    - 但整体是「日期时间」形态的字符串保持字符串，避免被当数字误判。
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        # 纯数字串才转 Decimal；带字母/冒号/连字符的按原字符串处理
        if _NUMERIC_RE.match(text):
            dec = _to_decimal(text)
            if dec is not None:
                return dec
        return text
    if isinstance(value, (int, float, Decimal)):
        return _to_decimal(value)
    if isinstance(value, datetime):
        return value.replace(microsecond=0)
    return value


def values_equal(a: Any, b: Any) -> bool:
    """空值安全的相等比较。

    - 两个都空（None / "" / 空白）→ **相等**
    - 一个空一个非空           → 不等
    - 都非空                   → 按规整后的值比较（``"2.4000"`` 与 ``Decimal("2.4000")`` 相等）
    """
    na, nb = _norm(a), _norm(b)
    if na is None and nb is None:
        return True
    if na is None or nb is None:
        return False
    if na == nb:
        return True
    # 日期 / 时间与字符串的宽松比较：库里可能存成 '2026-01-01' 文本
    if isinstance(na, (date, time)) or isinstance(nb, (date, time)):
        return str(na) == str(nb)
    return False


class Equal:
    """判重列比较器：逐列比较两行的防重键，全部相同即视为重复。"""

    def __init__(self, columns: Iterable[str]) -> None:
        self.columns = [str(c) for c in columns]

    def __call__(self, left: dict, right: dict) -> bool:
        for col in self.columns:
            if not values_equal(left.get(col), right.get(col)):
                return False
        return True

    def match(self, target: dict, rows: Iterable[dict]) -> dict | None:
        """在候选行里找第一条与 target 防重键完全相同的行。"""
        for row in rows:
            if self(target, row):
                return row
        return None


def best_candidate(columns: Iterable[str], key_values: dict) -> dict[str, Any]:
    """挑出可用于「圈候选行」的非空列及其值。

    空值无法用等值查询精确命中（NULL 不参与 = 比较），所以只拿非空列去
    构造 WHERE；空列留给 Python 逐列比较。若所有列都为空，返回空字典，
    调用方应当理解为「候选范围是该表全部行」。
    """
    out: dict[str, Any] = {}
    for col in columns:
        value = key_values.get(col)
        if not is_empty_key_value(value):
            out[col] = value
    return out
