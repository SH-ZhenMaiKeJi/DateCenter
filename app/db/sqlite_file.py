"""SQLite 业务库适配：用户上传的文件数据库。

与前两个适配模块最大的不同——**数据就是那个文件本身**。

文件托管约定（数据中心替用户保管文件）：
1. 文件必须放在 ``sqliteFolder`` 之下（环境变量 DC_SQLITE_FOLDER，
   默认 ``<项目根>/sqliteFolder``）；
2. 每次上传新建一个归属目录，目录名 = ``机器IP+yyMMddhhmmss``，
   IP 里的 ``.`` 用 ``_`` 替代（见 connection.upload_folder_name）；
3. 连接配置里**只记录相对子目录**（如 ``10_0_0_5+260101120000``），
   同时把用户机器上的原始路径原样记在 ``original_path`` 里备查；
4. 部署目录搬家时只需拷贝 sqliteFolder 整个目录，配置不用改。

写入纪律：
- 业务写入用只读连接（``mode=ro``）是打不开的，所以写连接
  （连接池）里对每次事务显式 begin，绝不执行 DDL；
- 探测/预览另开**只读连接**（``mode=ro``），确保查看数据不会改动文件；
- 不创建文件：业务路径不存在直接报错，避免用户写错路径时悄悄生成空库；
  唯一的例外是 create_empty()——用户在连接页显式要求「新建空库」时才建。
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any

from ..errors import AppError
from .dialect import SQLITE, claim_ident, quote_ident, quote_object, sample_sql


# ---------------------------------------------------------------- 路径


def existing_file(rel: str) -> Path:
    """相对子目录 → 绝对文件路径，并确认文件真实存在。"""
    from . import connection

    if not rel:
        raise AppError(400, "DB_FILE_REQUIRED", "SQLite 连接缺少数据库文件，请先上传 .db 文件")
    path = connection.resolve_file_path(rel)
    if not path.exists() or not path.is_file():
        raise AppError(
            404,
            "DB_FILE_NOT_FOUND",
            f"数据库文件不存在：{rel}（请确认已上传到 sqliteFolder 下）",
            {"db_file_path": rel},
        )
    return path


def _uri(path: Path, readonly: bool) -> str:
    # 用 file: URI 打开，才能带 mode=ro；Path.as_posix() 保证 Windows 盘符可用
    return f"file:{path.as_posix()}?mode={'ro' if readonly else 'rw'}"


def connect(
    path: Path, readonly: bool = False, autocommit: bool = False
) -> sqlite3.Connection:
    """打开文件库连接。

    - readonly=True：探测 / 预览用，mode=ro + query_only，绝不改文件；
    - autocommit=True：给连接池用。sqlite3 默认会自行管理 BEGIN，若上层再
      显式 ``BEGIN`` 就会报 "cannot start a transaction within a transaction"。
      关掉隐式事务后，由调用方（写入路径）显式 BEGIN/COMMIT/ROLLBACK，
      这与 SQL Server / MySQL 的事务行为一致。
    - mode=rw：文件不存在时报错，绝不凭空造库。
    """
    conn = sqlite3.connect(
        _uri(path, readonly),
        uri=True,
        timeout=10.0,
        check_same_thread=False,
        isolation_level=None if autocommit else "",
    )
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        if readonly:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("PRAGMA foreign_keys=ON")
    except sqlite3.Error:
        # 极老的库或不支持该 pragma 时不影响使用
        pass
    return conn


def create_empty(rel: str, *, overwrite: bool = False) -> dict:
    """在 sqliteFolder 下新建一个**只有文件名、没有任何表**的空库。

    为什么要这个函数：有些场景用户手上还没有现成的 .db 文件，
    只是想要一个空的文件库先接进来（再由配套工具建表）。
    这里只负责「把文件造出来」，连接配置仍由调用方保存。

    - 路径必须落在 sqliteFolder 下（经 resolve_file_path 校验）；
    - 已存在时默认报错，不覆盖用户已有数据；overwrite=True 才替换；
    - 不改变 connect() 的纪律：业务连接永远只读，建库只发生在这里。
    """
    path = connect_empty_file(rel, overwrite=overwrite)
    return {
        "db_file_path": rel,
        "folder": path.parent.name,
        "file_name": path.name,
        "file_path": str(path),
        "size": path.stat().st_size,
        "tables": 0,
    }


def connect_empty_file(rel: str, *, overwrite: bool = False) -> Path:
    """create_empty 的实际落盘步骤，返回绝对路径。"""
    from . import connection

    path = connection.resolve_file_path(rel)
    if path.exists():
        if not overwrite:
            raise AppError(
                409,
                "DB_FILE_EXISTS",
                f"sqliteFolder 下已存在同名文件：{rel}，请换个文件名（或勾选覆盖）",
                {"db_file_path": rel},
            )
        if path.is_dir():
            raise AppError(400, "DB_FILE_EXISTS", f"同名路径是个目录：{rel}")
    path.parent.mkdir(parents=True, exist_ok=True)

    try:
        conn = sqlite3.connect(str(path), timeout=10.0)
        try:
            # 空库只需一个合法的文件头；写一条 PRAGMA 让 SQLite 真正落盘
            conn.execute("PRAGMA user_version=0")
            # 顺手确认可写、且确实没有业务表
            tables = conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%'"
            ).fetchone()[0]
            if int(tables) and not overwrite:
                raise AppError(
                    409,
                    "DB_FILE_EXISTS",
                    f"文件 {rel} 里已有 {tables} 张表，不是空库，已放弃创建",
                    {"db_file_path": rel},
                )
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        try:
            if path.exists():
                path.unlink()
        except OSError:
            pass
        raise AppError(500, "CREATE_FAILED", f"创建空数据库失败：{exc}") from exc
    return path


def connect_readonly(rel: str) -> sqlite3.Connection:
    path = existing_file(rel)
    return connect(path, readonly=True)


def _split_object(physical_object: str) -> str:
    """SQLite 的表名不分架构；`main.表名` 这类写法只取最后一段。"""
    parts = [p.strip().strip("`").strip("[]") for p in str(physical_object).split(".") if p.strip()]
    if not parts:
        raise AppError(400, "BAD_PHYSICAL_OBJECT", "物理对象为空")
    return parts[-1]


# ---------------------------------------------------------------- 测试连接


def test_connection(config: dict) -> dict:
    """打开文件并列出对象数量。文件读不了 / 不是 SQLite 都给出明确原因。"""
    from .dialect import classify_error

    rel = config.get("db_file_path") or ""
    started = time.time()
    try:
        path = existing_file(rel)
    except AppError as exc:
        return {
            "ok": False,
            "error": exc.message,
            "kind": "file",
            "elapsed_ms": int((time.time() - started) * 1000),
        }
    try:
        conn = connect(path, readonly=True)
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "error": classify_error(exc, SQLITE),
            "kind": "file",
            "elapsed_ms": int((time.time() - started) * 1000),
        }
    try:
        row = conn.execute("SELECT sqlite_version()").fetchone()
        version = f"SQLite {row[0] if row else ''}"
        try:
            tables = int(
                conn.execute(
                    "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
                    "AND name NOT LIKE 'sqlite_%'"
                ).fetchone()[0]
            )
        except Exception:  # noqa: BLE001
            tables = None
        return {
            "ok": True,
            "version": version,
            "tables": tables,
            "file_path": str(path),
            "file_size": path.stat().st_size,
            "elapsed_ms": int((time.time() - started) * 1000),
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": classify_error(exc, SQLITE), "kind": "file"}
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------- 结构探测


def _master_rows(conn) -> list[tuple]:
    return _rows(
        conn,
        "SELECT name, type FROM sqlite_master "
        "WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%' "
        "ORDER BY type DESC, name",
    )


def _rows(conn, sql: str, params: tuple = ()) -> list:
    """查数据：兼容裸 sqlite3 连接与 dbutils 池化连接。

    连接池（PooledDB）交出的是 ``SteadyDBConnection``，它**不代理
    ``execute``**，只代理 ``cursor()``；直接 ``conn.execute(...)`` 会抛
    ``AttributeError: 'SteadyDBConnection' object has no attribute 'execute'``
    （SQL 控制台读目录时就是这个 500）。统一走 cursor 最稳。
    """
    cursor = conn.cursor()
    try:
        if params:
            cursor.execute(sql, params)
        else:
            cursor.execute(sql)
        return list(cursor.fetchall())
    finally:
        try:
            cursor.close()
        except Exception:  # noqa: BLE001
            pass


def _scalar(conn, sql: str, params: tuple = ()):
    """取第一行（可能为空行）。"""
    rows = _rows(conn, sql, params)
    return rows[0] if rows else None


def fetch_objects(conn, kinds: tuple[str, ...] = ("U", "V")) -> list[dict]:
    """列出文件库里的表与视图（kinds 与 SQL Server 对齐：U=表，V=视图）。"""
    wanted = set()
    if "U" in kinds:
        wanted.add("table")
    if "V" in kinds:
        wanted.add("view")
    objects: list[dict] = []
    for name, kind in _master_rows(conn):
        if kind not in wanted:
            continue
        objects.append(
            {
                "schema": "main",
                "name": name,
                "qualified": name,
                "type": "table" if kind == "table" else "view",
                "row_count": _count_rows(conn, name) if kind == "table" else 0,
            }
        )
    return objects


def _count_rows(conn, table: str) -> int:
    try:
        row = _scalar(
            conn, f"SELECT COUNT(*) FROM {quote_ident(claim_ident(table), SQLITE)}"
        )
        return int(row[0]) if row else 0
    except sqlite3.Error:
        return 0


def _object_kind(conn, name: str) -> str | None:
    row = _scalar(
        conn,
        "SELECT type FROM sqlite_master WHERE name = ? AND type IN ('table','view')",
        (name,),
    )
    return row[0] if row else None


def fetch_columns(conn, physical_object: str) -> list[dict]:
    table = _split_object(physical_object)
    if _object_kind(conn, table) is None:
        return []
    quoted = quote_ident(claim_ident(table), SQLITE)
    rows = _rows(conn, f"PRAGMA table_info({quoted})")
    # AUTOINCREMENT 只在建表语句里出现，PRAGMA 拿不到；自增判定靠
    # 「INTEGER + 主键」这一组合（SQLite 里 INTEGER PRIMARY KEY 就是 rowid 别名）。
    create_sql = _create_sql(conn, table)
    result: list[dict] = []
    for row in rows:
        # table_info 列序：cid, name, type, notnull, dflt_value, pk
        name, declared, notnull, default, pk = (
            row[1], row[2], row[3], row[4], row[5],
        )
        declared_text = str(declared or "")
        base_type = (declared_text.split("(")[0].strip().lower() or "text")
        is_pk = bool(pk)
        # SQLite 自增规则：声明类型恰为 INTEGER 的单列主键
        is_identity = is_pk and base_type == "integer"
        result.append(
            {
                "name": name,
                "type": declared_text or "TEXT",
                "type_name": base_type,
                "nullable": not int(notnull or 0),
                "identity": is_identity,
                "primary_key": is_pk,
                "primary_key_position": int(pk or 0),
                "default": default,
                "autoincrement": is_identity and "autoincrement" in create_sql.lower(),
            }
        )
    return result


def _create_sql(conn, table: str) -> str:
    """取建表语句（用于识别 AUTOINCREMENT 这类 PRAGMA 看不到的信息）。"""
    try:
        row = _scalar(
            conn,
            "SELECT sql FROM sqlite_master WHERE name = ? AND type = 'table'",
            (table,),
        )
    except sqlite3.Error:
        return ""
    return str(row[0] or "") if row else ""


def fetch_unique_indexes(conn, physical_object: str) -> list[dict]:
    """唯一索引 + 主键。

    SQLite 的特殊之处：``INTEGER PRIMARY KEY`` 是 rowid 别名，不出现在
    index_list 里，所以主键要单独补一条，否则防重键选了主键列会误报
    「未找到唯一索引」。
    """
    table = _split_object(physical_object)
    if _object_kind(conn, table) is None:
        return []
    quoted = quote_ident(claim_ident(table), SQLITE)
    grouped: dict[str, dict] = {}

    for idx in _rows(conn, f"PRAGMA index_list({quoted})"):
        # index_list 列：seq, name, unique, origin, partial
        idx_name, unique, origin = idx[1], idx[2], idx[3] if len(idx) > 3 else ""
        if not int(unique or 0):
            continue
        cols = [
            r[2]
            for r in _rows(
                conn, f"PRAGMA index_info({quote_ident(claim_ident(idx_name), SQLITE)})"
            )
            if r[2] is not None
        ]
        if not cols:
            continue
        grouped[idx_name] = {
            "name": idx_name,
            "is_primary_key": str(origin or "") == "pk",
            "columns": cols,
        }

    # 主键若已被自动索引覆盖（origin=pk）就不重复添加
    if not any(item["is_primary_key"] for item in grouped.values()):
        pk_cols = [c["name"] for c in fetch_columns(conn, table) if c.get("primary_key")]
        if pk_cols:
            grouped["PRIMARY"] = {
                "name": "PRIMARY",
                "is_primary_key": True,
                "columns": pk_cols,
            }

    return sorted(grouped.values(), key=lambda x: (not x["is_primary_key"], x["name"]))


def fetch_sample_rows(
    conn, physical_object: str, columns: list[str] | None, top: int = 20
) -> list[dict]:
    table = quote_object(_split_object(physical_object), SQLITE)
    cols = (
        ", ".join(quote_ident(claim_ident(c), SQLITE) for c in columns)
        if columns
        else "*"
    )
    sql = sample_sql(table, cols, top, SQLITE)
    cursor = conn.execute(sql)
    names = [d[0] for d in (cursor.description or [])]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def estimate_row_count(conn, physical_object: str) -> int | None:
    """SQLite 没有统计信息表，直接 COUNT(*)；预览场景数据量可控。"""
    try:
        return _count_rows(conn, _split_object(physical_object))
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------- 写入回填


# 声明类型里含这些关键字的列，按「定点数」对待：查询时按 Decimal 输出字符串。
# 原因：sqlite3 驱动把 NUMERIC/DECIMAL 列一律取成 float，
# 0.13 变成二进制浮点数，金额等字段会丢精度，且与 SQL Server / MySQL
# 「金额一律返回字符串」的口径不一致。
_DECIMAL_TYPE_HINTS = ("decimal", "numeric", "money")


def decimal_columns(conn, physical_object: str) -> set[str]:
    """找出声明为定点数的列（DECIMAL / NUMERIC / MONEY）。

    必须用 cursor：DBUtils 的池连接没有 execute() 方法。
    """
    out: set[str] = set()
    try:
        quoted = quote_ident(claim_ident(_split_object(physical_object)), SQLITE)
        cur = conn.cursor()
        cur.execute(f"PRAGMA table_info({quoted})")
        for row in cur.fetchall():
            declared = str(row[2] or "").lower()
            if any(hint in declared for hint in _DECIMAL_TYPE_HINTS):
                out.add(str(row[1]))
    except (sqlite3.Error, AttributeError):
        return set()
    return out


def last_identity_values(conn, entity, data: dict) -> dict:
    """新增一行后取回联合主键（自增列用 last_insert_rowid()）。

    SQL Server 用 OUTPUT INSERTED.* 一次拿回；SQLite / MySQL 没有这个语法，
    只能在 INSERT 之后单独查询。

    注意：``last_insert_rowid()`` 是**连接级**状态，必须在同一个连接上、
    INSERT 之后立刻取；DBUtils 的 PooledDB 在归还/复用时会重置连接状态，
    所以调用方必须在 conn.commit() 之前调用本函数。
    """
    values: dict[str, Any] = {}
    rowid: int | None = None
    try:
        # 必须用 cursor：DBUtils 的 PooledDedicatedDBConnection 没有 execute()，
        # 只有 conn.cursor() 可用。
        cur = conn.cursor()
        cur.execute("SELECT last_insert_rowid()")
        row = cur.fetchone()
        rowid = int(row[0]) if row else None
    except Exception:  # noqa: BLE001
        rowid = None
    for col in entity.identity_key:
        if data.get(col) is not None:
            values[col] = data[col]
        elif rowid:
            values[col] = rowid
    return values
