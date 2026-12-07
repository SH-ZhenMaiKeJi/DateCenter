"""执行与类型转换（设计方案 6.5 / 11.3）。

类型映射要点（三种数据库统一口径）：
- money / decimal → Decimal → JSON 输出为**字符串**（保精度，前端不丢小数位）；
  MySQL 的 DECIMAL、SQLite 的 NUMERIC 同样被驱动取成 Decimal，因此口径一致；
- datetime → ISO 字符串；date → ISO 日期；bit → bool；NULL → None；
- SQLite 的 BLOB → 小则十六进制，大则占位描述。

执行层三种驱动共用一套 ``execute_*``：SQL 里的占位符一律是 `?`，
只有 MySQL 在执行前经 ``connection.sql_text()`` 换成 `%s`。
"""

from __future__ import annotations

import datetime as _dt
import decimal
from typing import Any

from ..db import connection as db_connection
from ..db import dialect
from ..errors import AppError


def to_json_value(value: Any) -> Any:
    """把数据库返回值转成可 JSON 化的值。"""
    if value is None:
        return None
    if isinstance(value, decimal.Decimal):
        # 字符串不只是"能序列化"，更是保精度的唯一稳妥表达
        return format(value, "f")
    if isinstance(value, _dt.datetime):
        return value.isoformat(sep="T", timespec="seconds")
    if isinstance(value, _dt.date):
        return value.isoformat()
    if isinstance(value, _dt.time):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        if len(raw) <= 64:
            return raw.hex()
        return f"<binary {len(raw)} bytes>"
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float, str)):
        return value
    return str(value)


def row_to_dict(columns: list[str], row: Any) -> dict:
    return {col: to_json_value(row[i]) for i, col in enumerate(columns)}


def normalize_params(values: list[Any]) -> list[Any]:
    """把请求里的值规整成驱动能接受的形式（主要是 Decimal/日期）。"""
    return [v for v in values]


def execute_query(
    conn,
    sql: str,
    params: list[Any],
    db_type: str = dialect.SQLSERVER,
    row_converter: Any = None,
) -> list[dict]:
    """执行查询并转成 JSON 友好结构。

    row_converter(columns, row) -> dict 可覆盖默认的逐值转换，
    用于 SQLite 定点数列的精度处理（见 decimal_row_converter）。
    """
    try:
        cursor = conn.cursor()
        cursor.execute(db_connection.sql_text(sql, db_type), params)
        columns = [d[0] for d in cursor.description or []]
        rows = cursor.fetchall()
        if row_converter is not None:
            return [row_converter(columns, row) for row in rows]
        return [row_to_dict(columns, row) for row in rows]
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise AppError(
            500, "DB_ERROR", f"查询执行失败：{dialect.classify_error(exc, db_type)}"
        ) from exc


def decimal_row_converter(decimal_columns: set[str]):
    """生成整行转换器：声明为定点数的列输出字符串，其余照常。

    背景：sqlite3 驱动把 NUMERIC / DECIMAL 列一律取成 float，
    0.13 变成二进制浮点数；而 SQL Server / MySQL 的 decimal 会被取成
    Decimal，我们统一输出字符串（保精度）。为保持「金额一律是字符串」
    的同一口径，SQLite 里声明为定点数的列在这里转成 Decimal 再格式化。
    """
    from decimal import Decimal, InvalidOperation

    def convert(columns: list[str], row: Any) -> dict:
        out: dict = {}
        for i, col in enumerate(columns):
            value = row[i]
            if col in decimal_columns and isinstance(value, (int, float)):
                try:
                    out[col] = format(Decimal(str(value)), "f")
                    continue
                except (InvalidOperation, ValueError):
                    pass
            out[col] = to_json_value(value)
        return out

    return convert


def execute_scalar(conn, sql: str, params: list[Any], db_type: str = dialect.SQLSERVER) -> Any:
    try:
        cursor = conn.cursor()
        cursor.execute(db_connection.sql_text(sql, db_type), params)
        row = cursor.fetchone()
        return row[0] if row else None
    except Exception as exc:  # noqa: BLE001
        raise AppError(
            500, "DB_ERROR", f"查询执行失败：{dialect.classify_error(exc, db_type)}"
        ) from exc


def execute_write(conn, sql: str, params: list[Any], db_type: str = dialect.SQLSERVER) -> int:
    """执行写语句，返回受影响行数（三种驱动都支持 cursor.rowcount）。"""
    try:
        cursor = conn.cursor()
        cursor.execute(db_connection.sql_text(sql, db_type), params)
        rowcount = getattr(cursor, "rowcount", None)
        return int(rowcount) if rowcount is not None and rowcount >= 0 else 0
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise AppError(
            500, "DB_ERROR", f"写入执行失败：{dialect.classify_error(exc, db_type)}"
        ) from exc


def last_inserted_identity(conn, entity, data: dict) -> dict:
    """新增后取回联合主键（MySQL / SQLite 用；SQL Server 走 OUTPUT）。"""
    db_type = entity.db_type
    if db_type == dialect.SQLSERVER:
        return {}
    if db_type == dialect.SQLITE:
        from ..db import sqlite_file

        return sqlite_file.last_identity_values(conn, entity, data)

    values: dict[str, Any] = {}
    for col in entity.identity_key:
        if data.get(col) is not None:
            values[col] = data[col]
    missing = [c for c in entity.identity_key if c not in values]
    if missing:
        scalar = execute_scalar(conn, "SELECT LAST_INSERT_ID()", [], db_type)
        if scalar is not None:
            for col in missing:
                values[col] = scalar
    return values
