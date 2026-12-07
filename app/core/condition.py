"""条件对象 → 参数化 WHERE（设计方案 3.1 / 6.2）。

两条硬性纪律（对三种数据库同样成立）：
1. 列名一律先经可读字段白名单校验再转义：
   - SQL Server `[列名]`；
   - MySQL / SQLite `` `列名` ``（由 dialect.quote_ident 按库选择）；
2. 值一律走参数占位符，永不拼进语句。占位符统一用 `?`：
   - pyodbc（ODBC）与 sqlite3 只认 `?`；
   - MySQL 在执行前由 db.connection.sql_text() 换成 `%s`。
"""

from __future__ import annotations

from typing import Any

from ..db import dialect
from ..errors import bad_condition, field_not_readable
from ..schemas import COMPARE_OPS, LIKE_OPS, NULL_OPS, RANGE_OPS, SET_OPS, Group, Rule
from .entity import Entity

# 单条语句 IN 列表的安全上限（设计方案 6.9）。三种库都有各自的硬上限，
# 这里取最保守的 1000，超出要求拆批。
MAX_IN_ITEMS = 1000


def quote_ident(name: str) -> str:
    """默认按 SQL Server 转义（保留旧调用）；新代码请传 db_type。"""
    return dialect.quote_ident(name, dialect.SQLSERVER)


class ParamBag:
    """按顺序收集参数值的容器，占位符统一用 `?`。

    必须是 `?`：
    - pyodbc 走 ODBC 的参数机制，只认按位置排列的 `?`；`@p0` 会被当成
      SQL Server 变量，报 "The SQL contains 0 parameter markers"；
    - sqlite3 只认 `?`（或具名 `:name`），不认 `%s`。
    MySQL 的 `%s` 由执行层翻译，生成语句时不用操心。
    """

    def __init__(self, db_type: str = dialect.SQLSERVER) -> None:
        self.values: list[Any] = []
        self.db_type = db_type

    def add(self, value: Any) -> str:
        """追加一个参数，返回占位符。"""
        self.values.append(dialect.coerce_param(value, self.db_type))
        return "?"


def _check_field(entity: Entity, field: str) -> str:
    if not entity.is_readable(field):
        raise field_not_readable(entity.name, field)
    ident = dialect.claim_ident(field)
    return dialect.quote_ident(ident, entity.db_type)


def build_where(entity: Entity, conditions: list[Any], params: ParamBag) -> str:
    """返回 'WHERE ...' 片段（无条件时返回空串）。"""
    if not conditions:
        return ""
    clauses = [_build_item(entity, item, params) for item in conditions]
    clauses = [c for c in clauses if c]
    if not clauses:
        return ""
    return " WHERE " + " AND ".join(clauses)


def _build_item(entity: Entity, item: Any, params: ParamBag) -> str:
    if isinstance(item, Group) or (
        isinstance(item, dict) and "logic" in item and "children" in item
    ):
        return _build_group(entity, item, params)
    return _build_rule(entity, item, params)


def _build_group(entity: Entity, group: Any, params: ParamBag) -> str:
    children = group.children if isinstance(group, Group) else group["children"]
    logic = (group.logic if isinstance(group, Group) else group.get("logic", "or")) or "or"
    parts = [_build_item(entity, child, params) for child in children]
    parts = [p for p in parts if p]
    if not parts:
        return ""
    if len(parts) == 1:
        return parts[0]
    joiner = " OR " if str(logic).lower() == "or" else " AND "
    return "(" + joiner.join(parts) + ")"


def _build_rule(entity: Entity, rule: Any, params: ParamBag) -> str:
    field = rule.field if isinstance(rule, Rule) else rule["field"]
    op = rule.op if isinstance(rule, Rule) else rule["op"]
    value = rule.value if isinstance(rule, Rule) else rule.get("value")

    col = _check_field(entity, field)

    if op in COMPARE_OPS:
        if value is None:
            raise bad_condition(f"操作符「{op}」需要 value")
        sql_op = "=" if op == "=" else op
        return f"{col} {sql_op} {params.add(value)}"

    if op in SET_OPS:
        values = list(value)
        if not values:
            # in () 是非法 SQL；notIn () 恒真
            if op == "in":
                return "1 = 0"
            return "1 = 1"
        if len(values) > MAX_IN_ITEMS:
            raise bad_condition(
                f"「{op}」的元素超过 {MAX_IN_ITEMS} 个，请拆批查询"
            )
        placeholders = ", ".join(params.add(v) for v in values)
        keyword = "IN" if op == "in" else "NOT IN"
        return f"{col} {keyword} ({placeholders})"

    if op in LIKE_OPS:
        if value is None:
            raise bad_condition(f"操作符「{op}」需要 value")
        text = dialect.escape_like(str(value), entity.db_type)
        # like     = 模糊包含，两端加 %
        # likeLeft = 前缀匹配，仅右端加 %
        # MySQL / SQLite 需要显式 ESCAPE，SQL Server 用方括号转义不需要
        pattern = f"%{text}%" if op == "like" else f"{text}%"
        return (
            f"{col} LIKE {params.add(pattern)}"
            f"{dialect.like_suffix(entity.db_type)}"
        )

    if op in NULL_OPS:
        return f"{col} IS NULL" if op == "null" else f"{col} IS NOT NULL"

    if op in RANGE_OPS:
        low, high = value
        return f"{col} BETWEEN {params.add(low)} AND {params.add(high)}"

    raise bad_condition(f"不支持的操作符「{op}」")
