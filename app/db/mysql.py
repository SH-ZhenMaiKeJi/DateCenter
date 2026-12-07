"""MySQL 适配：表/视图清单、列、唯一索引、样例行、行数估计、测试连接。

与 SQL Server 的差异（全部收敛在本模块与 ``dialect.py``）：
- 标识符用反引号 `` ` ``，不用方括号；
- 分页用 ``LIMIT ? OFFSET ?``，没有 TOP；
- 自增主键回填用 ``LAST_INSERT_ID()``（SQL Server 是 OUTPUT INSERTED.*）；
- LIKE 的转义符是反斜杠，字面 `%`/`_` 要写成 `\\%` / `\\_`；
- 行数估计直接取 information_schema.TABLES.TABLE_ROWS（不扫表）。

驱动为 pymysql（**可选依赖**）。未安装时只有连接 MySQL 才会提示，
不影响 SQL Server / SQLite；提示里带确切的安装命令（见 dialect.mysql_driver_hint）。
"""

from __future__ import annotations

import time
from typing import Any

from ..config.settings import SETTINGS
from ..errors import AppError
from . import dialect
from .dialect import MYSQL, claim_ident, quote_ident, sample_sql

# MySQL 的 information_schema 里表名大小写行为取决于 lower_case_table_names，
# 目标端可能是 Linux（区分大小写）或 Windows（不区分），所以这里统一用
# 精确匹配 + 有意义的报错，不做模糊匹配，避免误选中同名不同表。


def _connect_kwargs(config: dict, password: str) -> dict[str, Any]:
    from .mssql import _coerce_options

    options = _coerce_options(config.get("options"))
    kwargs: dict[str, Any] = {
        "host": config.get("server") or "127.0.0.1",
        "port": int(config.get("port") or 3306),
        "user": config.get("username") or "root",
        "password": password,
        "database": config.get("database") or None,
        "charset": options.get("charset") or "utf8mb4",
        "connect_timeout": SETTINGS.connect_timeout,
        "read_timeout": SETTINGS.command_timeout,
        "autocommit": True,
    }
    if "ssl" in options and options["ssl"].lower() not in ("0", "false", ""):
        kwargs["ssl"] = {}
    return kwargs


def _require_pymysql():
    """取 pymysql；缺驱动时抛出带安装命令的提示（与 connection 同一措辞）。"""
    from ..errors import AppError

    ok, _reason = dialect.mysql_driver_available()
    if not ok:
        raise AppError(500, "DRIVER_MISSING", dialect.mysql_driver_hint())
    import pymysql  # noqa: F811

    return pymysql


# ---------------------------------------------------------------- 测试连接


def test_connection(config: dict) -> dict:
    """独立短连接测试：连上后执行 SELECT VERSION() 并列出可见表数量。"""
    if not config:
        return {"ok": False, "error": "未配置连接", "kind": "config"}
    from ..config.crypto import decrypt_password
    from .dialect import classify_error

    try:
        pymysql = _require_pymysql()
    except AppError as exc:
        return {"ok": False, "error": exc.message, "kind": "driver"}
    try:
        password = decrypt_password(config.get("password_enc") or "")
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"密码无法解密：{exc}", "kind": "secret"}

    started = time.time()
    try:
        conn = pymysql.connect(**_connect_kwargs(config, password))
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "error": classify_error(exc, MYSQL),
            "kind": "connect",
            "elapsed_ms": int((time.time() - started) * 1000),
        }
    try:
        cur = conn.cursor()
        cur.execute("SELECT VERSION()")
        row = cur.fetchone()
        version = str(row[0]) if row else ""
        tables = None
        try:
            cur.execute(
                "SELECT COUNT(*) FROM information_schema.TABLES "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_TYPE = 'BASE TABLE'"
            )
            hit = cur.fetchone()
            tables = int(hit[0]) if hit else 0
        except Exception:  # noqa: BLE001 - 权限不足不影响"连接成功"判定
            tables = None
        cur.close()
        return {
            "ok": True,
            "version": f"MySQL {version}",
            "tables": tables,
            "elapsed_ms": int((time.time() - started) * 1000),
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": classify_error(exc, MYSQL), "kind": "query"}
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------- 结构探测


def _split_object(physical_object: str) -> tuple[str, str]:
    """`库.表` → (库, 表)；只给表名时库为 None（即连接里指定的库）。"""
    parts = [p.strip().strip("`") for p in str(physical_object).split(".") if p.strip()]
    if not parts:
        raise AppError(400, "BAD_PHYSICAL_OBJECT", "物理对象为空")
    if len(parts) == 1:
        return "", parts[0]
    return parts[-2], parts[-1]


def _query(conn, sql: str, params: tuple | list = ()) -> list[tuple]:
    cur = conn.cursor()
    try:
        cur.execute(sql, params)
        return list(cur.fetchall() or [])
    finally:
        try:
            cur.close()
        except Exception:  # noqa: BLE001
            pass


def fetch_objects(conn, kinds: tuple[str, ...] = ("U", "V")) -> list[dict]:
    """列出当前库的表与视图。kinds 里的 'U' 表示表、'V' 表示视图，与 SQL Server 对齐。"""
    wanted: list[str] = []
    if "U" in kinds:
        wanted.append("BASE TABLE")
    if "V" in kinds:
        wanted.append("VIEW")
    if not wanted:
        return []
    placeholders = ", ".join("%s" for _ in wanted)
    sql = (
        "SELECT TABLE_SCHEMA, TABLE_NAME, TABLE_TYPE, COALESCE(TABLE_ROWS, 0) "
        "FROM information_schema.TABLES "
        "WHERE TABLE_SCHEMA = DATABASE() "
        f"AND TABLE_TYPE IN ({placeholders}) "
        "ORDER BY TABLE_TYPE, TABLE_NAME"
    )
    rows = _query(conn, sql, wanted)
    return [
        {
            "schema": row[0],
            "name": row[1],
            "qualified": f"{row[0]}.{row[1]}",
            "type": "table" if str(row[2]).upper() == "BASE TABLE" else "view",
            "row_count": int(row[3] or 0),
        }
        for row in rows
    ]


def _column_rows(conn, schema: str, table: str) -> list[tuple]:
    sql = (
        "SELECT COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, EXTRA, COLUMN_DEFAULT, CHARACTER_MAXIMUM_LENGTH "
        "FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA = COALESCE(NULLIF(%s, ''), DATABASE()) AND TABLE_NAME = %s "
        "ORDER BY ORDINAL_POSITION"
    )
    return _query(conn, sql, (schema, table))


def fetch_columns(conn, physical_object: str) -> list[dict]:
    schema, table = _split_object(physical_object)
    rows = _column_rows(conn, schema, table)
    result: list[dict] = []
    for name, column_type, is_nullable, extra, default, char_len in rows:
        extra_text = str(extra or "")
        result.append(
            {
                "name": name,
                "type": str(column_type or ""),
                "type_name": str(column_type or "").split("(")[0].lower(),
                "nullable": str(is_nullable).upper() == "YES",
                # auto_increment 即自增主键，对应 SQL Server 的 is_identity
                "identity": "auto_increment" in extra_text.lower(),
                "default": default,
                "extra": extra_text or None,
                "length": char_len,
            }
        )
    return result


def fetch_unique_indexes(conn, physical_object: str) -> list[dict]:
    schema, table = _split_object(physical_object)
    sql = (
        "SELECT INDEX_NAME, NON_UNIQUE, COLUMN_NAME, SEQ_IN_INDEX "
        "FROM information_schema.STATISTICS "
        "WHERE TABLE_SCHEMA = COALESCE(NULLIF(%s, ''), DATABASE()) AND TABLE_NAME = %s "
        "ORDER BY INDEX_NAME, SEQ_IN_INDEX"
    )
    grouped: dict[str, dict] = {}
    for index_name, non_unique, column_name, _seq in _query(conn, sql, (schema, table)):
        if int(non_unique or 0) != 0:
            continue  # 非唯一索引与防重键无关
        item = grouped.setdefault(
            index_name,
            {
                "name": index_name,
                "is_primary_key": str(index_name).upper() == "PRIMARY",
                "columns": [],
            },
        )
        item["columns"].append(column_name)
    # 主键排在最前，便于配置页优先选择
    return sorted(grouped.values(), key=lambda x: (not x["is_primary_key"], x["name"]))


def fetch_sample_rows(
    conn, physical_object: str, columns: list[str] | None, top: int = 20
) -> list[dict]:
    # 本模块的 SQL 直接交给 pymysql，占位符按 pymysql 的写法（%s）；
    # 只有经过 connection.sql_text() 的「业务 SQL」才由 `?` 转成 `%s`。
    table = ".".join(
        quote_ident(part, MYSQL)
        for part in [p.strip().strip("`") for p in str(physical_object).split(".") if p.strip()]
    )
    cols = ", ".join(quote_ident(claim_ident(c), MYSQL) for c in columns) if columns else "*"
    sql = sample_sql(table, cols, top, MYSQL)
    return _rows_as_dicts(conn, sql)


def _rows_as_dicts(conn, sql: str) -> list[dict]:
    cur = conn.cursor()
    try:
        cur.execute(sql)
        names = [d[0] for d in (cur.description or [])]
        return [dict(zip(names, row)) for row in cur.fetchall()]
    finally:
        try:
            cur.close()
        except Exception:  # noqa: BLE001
            pass


def estimate_row_count(conn, physical_object: str) -> int | None:
    """用 information_schema.TABLES.TABLE_ROWS 估计行数，避免 COUNT(*) 扫表。"""
    schema, table = _split_object(physical_object)
    sql = (
        "SELECT COALESCE(TABLE_ROWS, 0) FROM information_schema.TABLES "
        "WHERE TABLE_SCHEMA = COALESCE(NULLIF(%s, ''), DATABASE()) AND TABLE_NAME = %s"
    )
    try:
        rows = _query(conn, sql, (schema, table))
    except Exception:  # noqa: BLE001 - 权限不足时不阻断预览
        return None
    return int(rows[0][0] or 0) if rows else None
