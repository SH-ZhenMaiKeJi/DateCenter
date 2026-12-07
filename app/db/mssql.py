"""SQL Server 适配（设计方案 6.1 / 6.8 / 9.4）。

本模块只负责 **SQL Server 自己** 那部分：
- ODBC 连接串拼装、连接池构建；
- 测试连接、表/视图清单、列、唯一索引、样例行、行数估计。

多库分发（找哪个适配模块、池怎么分侧缓存）在 ``app/db/connection.py``；
SQL 方言（标识符转义、分页、LIKE 转义）在 ``app/db/dialect.py``。

要点：
- 用 pyodbc + DBUtils.PooledDB，禁止每请求新建连接；
- 连接串由 SQLite 里的连接配置拼出，密码解密后使用；
- 独立提供「测试连接」（不经业务池）与「表结构探测」。
"""

from __future__ import annotations

import functools
import json
import time
from typing import Any

from dbutils.pooled_db import PooledDB

from ..config.crypto import decrypt_password
from ..config.settings import SETTINGS
from ..errors import AppError

# 本机可用的 SQL Server ODBC 驱动，按优先级排列。
# 新到旧依次尝试，取第一个真实安装的，避免把驱动名写死后换机器就报错。
PREFERRED_DRIVERS = (
    "ODBC Driver 18 for SQL Server",
    "ODBC Driver 17 for SQL Server",
    "SQL Server Native Client 11.0",
    "SQL Server",
)
DEFAULT_DRIVER = PREFERRED_DRIVERS[0]

try:  # pyodbc 只在真正连 SQL Server 时才需要
    import pyodbc  # type: ignore

    _PYODBC_IMPORT_ERROR: Exception | None = None
except Exception as exc:  # noqa: BLE001 - 例如未安装 pyodbc
    pyodbc = None  # type: ignore[assignment]
    _PYODBC_IMPORT_ERROR = exc


def _require_pyodbc() -> None:
    if pyodbc is None:  # pragma: no cover - 取决于部署环境
        raise AppError(
            500,
            "DRIVER_MISSING",
            f"未安装 SQL Server 驱动 pyodbc（pip install pyodbc）：{_PYODBC_IMPORT_ERROR}",
        )


def _coerce_options(options: Any) -> dict[str, str]:
    if isinstance(options, dict):
        return {str(k): str(v) for k, v in options.items()}
    if isinstance(options, str) and options.strip():
        try:
            parsed = json.loads(options)
        except ValueError:
            return {}
        if isinstance(parsed, dict):
            return {str(k): str(v) for k, v in parsed.items()}
    return {}


def resolve_driver(driver: str | None) -> str:
    """确定实际使用的 ODBC 驱动名。

    driver 为空时不能拼出 `DRIVER={}`——那会得到一条毫无意义的连接串，
    SQL 驱动管理器抛 IM002「未发现数据源名称」，看着像"驱动没装"，
    实际只是没填驱动名。这里按「配置值 → 18 → 17 → 旧版」依次回落，
    挑第一个本机真实安装的。
    """
    name = (driver or "").strip()
    if name:
        return name
    try:
        import pyodbc

        installed = list(pyodbc.drivers())
    except Exception:  # noqa: BLE001 - 取不到清单时用最常见的一款
        return DEFAULT_DRIVER
    for candidate in PREFERRED_DRIVERS:
        if candidate in installed:
            return candidate
    # 本机一个都没装：返回默认名，由连接阶段给出明确的驱动错误
    return DEFAULT_DRIVER


def build_connection_string(config: dict, password: str | None = None) -> str:
    """由配置拼 ODBC 连接串。密码单独传入，避免误把密文塞进串里。"""
    parts = [f"DRIVER={{{resolve_driver(config.get('driver'))}}}"]
    server = config["server"]
    if config.get("port"):
        server = f"{server},{config['port']}"
    parts.append(f"SERVER={server}")
    parts.append(f"DATABASE={config['database']}")
    if password is not None:
        parts.append(f"UID={config['username']}")
        parts.append(f"PWD={password}")

    # 默认：加密传输 + 信任自签证书（内网 SQL Server 常见）
    merged = {"Encrypt": "yes", "TrustServerCertificate": "yes"}
    merged.update(_coerce_options(config.get("options")))
    for key, value in merged.items():
        parts.append(f"{key}={value}")

    parts.append(f"Connection Timeout={SETTINGS.connect_timeout}")
    return ";".join(parts)


# ---------------------------------------------------------------- 连接池


def build_pool(config: dict) -> PooledDB:
    """构建 SQL Server 连接池（缓存在 connection.py，本函数只负责造）。"""
    _require_pyodbc()
    try:
        password = decrypt_password(config.get("password_enc") or "")
    except Exception as exc:  # noqa: BLE001
        raise AppError(
            500, "PASSWORD_DECRYPT_FAILED", f"连接密码无法解密：{exc}"
        ) from exc

    conn_str = build_connection_string(config, password)

    # pyodbc.connect 的签名是 connect(str, autocommit=False, timeout=0, **kwargs)，
    # 连接串只能作为**第一个位置参数**传入，没有 connString 关键字。
    # 若直接写 PooledDB(creator=pyodbc.connect, connString=...)，
    # 该关键字会被当成 ODBC 属性，导致实际以空串连接，报 IM002。
    #
    # 而 DBUtils 的 steady_db 需要通过 creator 的 DBAPI 异常属性
    # （OperationalError 等）来判定连接故障并触发重连，
    # 因此 creator 必须是 pyodbc 模块本身。这里用 functools.partial
    # 保留连接串参数，再把模块的异常类挂到 partial 对象上。
    creator = functools.partial(
        pyodbc.connect,
        conn_str,
        timeout=SETTINGS.connect_timeout,
        autocommit=False,
    )
    for attr in (
        "Error",
        "Warning",
        "InterfaceError",
        "DatabaseError",
        "DataError",
        "OperationalError",
        "IntegrityError",
        "InternalError",
        "ProgrammingError",
        "NotSupportedError",
    ):
        if hasattr(pyodbc, attr) and not hasattr(creator, attr):
            setattr(creator, attr, getattr(pyodbc, attr))

    # steady_db 还需要 threadsafety 判断连接能否跨线程复用
    creator.threadsafety = getattr(pyodbc, "threadsafety", 2)
    creator.paramstyle = getattr(pyodbc, "paramstyle", "qmark")
    creator.apilevel = getattr(pyodbc, "apilevel", "2.0")

    try:
        return PooledDB(
            creator=creator,
            maxconnections=10,
            mincached=1,
            maxcached=4,
            blocking=True,
            ping=1,
        )
    except Exception as exc:  # noqa: BLE001
        raise AppError(500, "DB_ERROR", f"连接池创建失败：{exc}") from exc


# ---------------------------------------------------------------- 测试连接


def test_connection(config: dict) -> dict:
    """独立短连接测试，不经业务池（设计方案 6.1）。"""
    if not config:
        return {"ok": False, "error": "未配置连接", "kind": "config"}
    if pyodbc is None:  # pragma: no cover
        return {
            "ok": False,
            "error": f"未安装 SQL Server 驱动 pyodbc：{_PYODBC_IMPORT_ERROR}",
            "kind": "driver",
        }
    try:
        password = decrypt_password(config.get("password_enc") or "")
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"密码无法解密：{exc}", "kind": "secret"}

    conn_str = build_connection_string(config, password)
    started = time.time()
    try:
        conn = pyodbc.connect(conn_str, timeout=SETTINGS.connect_timeout)
    except pyodbc.Error as exc:
        from .dialect import SQLSERVER, classify_error

        return {
            "ok": False,
            "error": classify_error(exc, SQLSERVER),
            "kind": "connect",
            "elapsed_ms": int((time.time() - started) * 1000),
        }
    except Exception as exc:  # noqa: BLE001 - 例如驱动未安装
        return {"ok": False, "error": str(exc), "kind": "driver"}

    try:
        # 必须先把 cursor 绑到变量：pyodbc 中临时 cursor 会被立刻回收，
        # 链式 conn.cursor().execute(...) 会报 "Attempt to use a closed cursor"
        cur = conn.cursor()
        cur.execute("SELECT @@VERSION AS v")
        row = cur.fetchone()
        version = (row[0] or "").splitlines()[0] if row else ""
        return {
            "ok": True,
            "version": version,
            "elapsed_ms": int((time.time() - started) * 1000),
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc), "kind": "query"}
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------- 表结构探测

_NUMERIC_TYPES_NO_SIZE = {
    "int", "bigint", "smallint", "tinyint", "bit", "datetime", "datetime2",
    "date", "time", "money", "smallmoney", "float", "real", "uniqueidentifier",
    "text", "ntext", "image", "xml",
}


def _format_type(type_name: str, max_length: int, precision: int, scale: int) -> str:
    if type_name in ("decimal", "numeric"):
        return f"{type_name}({precision},{scale})"
    if type_name in _NUMERIC_TYPES_NO_SIZE:
        return type_name
    length = max_length
    if type_name in ("nvarchar", "nchar") and length and length > 0:
        length = length // 2
    if length == -1:
        return f"{type_name}(max)"
    if length and length > 0:
        return f"{type_name}({length})"
    return type_name


def fetch_objects(conn, kinds: tuple[str, ...] = ("U", "V")) -> list[dict]:
    """列出库中的表与视图（供数据浏览页左侧清单使用）。

    kinds: 'U' 用户表，'V' 视图。

    注意：sys.objects.type 是 char(2) 定长列，取回值带有尾部空格（'U ' / 'V '），
    必须 RTRIM，否则与 'U' 比较永远不成立，所有对象都会被误判成视图。
    """
    placeholders = ", ".join("?" for _ in kinds)
    sql = f"""
        SELECT s.name AS schema_name, o.name AS object_name,
               RTRIM(o.type) AS object_type,
               CAST(ISNULL(SUM(p.row_count), 0) AS BIGINT) AS row_count
        FROM sys.objects o
        JOIN sys.schemas s ON o.schema_id = s.schema_id
        LEFT JOIN sys.indexes i
               ON o.object_id = i.object_id AND i.index_id IN (0, 1)
        LEFT JOIN sys.dm_db_partition_stats p
               ON o.object_id = p.object_id AND p.index_id = i.index_id
        WHERE o.type IN ({placeholders}) AND o.is_ms_shipped = 0
        GROUP BY s.name, o.name, o.type
        ORDER BY RTRIM(o.type), s.name, o.name
    """
    cur = conn.cursor()
    cur.execute(sql, list(kinds))
    return [
        {
            "schema": row.schema_name,
            "name": row.object_name,
            "qualified": f"{row.schema_name}.{row.object_name}",
            "type": "table" if str(row.object_type).strip().upper() == "U" else "view",
            "row_count": int(row.row_count or 0),
        }
        for row in cur.fetchall()
    ]


def fetch_columns(conn, physical_object: str) -> list[dict]:
    sql = """
        SELECT c.name AS name, t.name AS type_name, c.max_length AS max_length,
               c.precision AS precision, c.scale AS scale,
               c.is_nullable AS is_nullable, c.is_identity AS is_identity
        FROM sys.columns c
        JOIN sys.types t ON c.user_type_id = t.user_type_id
        WHERE c.object_id = OBJECT_ID(?)
        ORDER BY c.column_id
    """
    cur = conn.cursor()
    cur.execute(sql, physical_object)
    rows = cur.fetchall()
    return [
        {
            "name": row.name,
            "type": _format_type(row.type_name, row.max_length, row.precision, row.scale),
            "type_name": row.type_name,
            "nullable": bool(row.is_nullable),
            "identity": bool(row.is_identity),
        }
        for row in rows
    ]


def fetch_unique_indexes(conn, physical_object: str) -> list[dict]:
    """库中真实存在的唯一索引及其列组合——配置页据此点选防重键。"""
    sql = """
        SELECT i.name AS index_name, i.is_primary_key AS is_pk,
               c.name AS column_name
        FROM sys.indexes i
        JOIN sys.index_columns ic
          ON i.object_id = ic.object_id AND i.index_id = ic.index_id
        JOIN sys.columns c
          ON ic.object_id = c.object_id AND ic.column_id = c.column_id
        WHERE i.object_id = OBJECT_ID(?)
          AND i.is_unique = 1
          AND ic.is_included_column = 0
        ORDER BY i.index_id, ic.key_ordinal
    """
    cur = conn.cursor()
    cur.execute(sql, physical_object)
    rows = cur.fetchall()
    grouped: dict[str, dict] = {}
    for row in rows:
        item = grouped.setdefault(
            row.index_name,
            {"name": row.index_name, "is_primary_key": bool(row.is_pk), "columns": []},
        )
        item["columns"].append(row.column_name)
    return list(grouped.values())


def fetch_sample_rows(
    conn, physical_object: str, columns: list[str] | None, top: int = 20
) -> list[dict]:
    from .dialect import SQLSERVER, quote_ident, quote_object, sample_sql

    table = quote_object(physical_object, SQLSERVER)
    cols = ", ".join(quote_ident(c, SQLSERVER) for c in columns) if columns else "*"
    sql = sample_sql(table, cols, top, SQLSERVER)
    cursor = conn.cursor()
    cursor.execute(sql)
    names = [d[0] for d in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def estimate_row_count(conn, physical_object: str) -> int | None:
    """行数估计，避免 COUNT(*) 扫表。"""
    sql = """
        SELECT SUM(p.row_count) AS row_count
        FROM sys.dm_db_partition_stats p
        JOIN sys.indexes i ON p.object_id = i.object_id AND p.index_id = i.index_id
        WHERE p.object_id = OBJECT_ID(?) AND i.index_id IN (0, 1)
    """
    try:
        cur = conn.cursor()
        cur.execute(sql, physical_object)
        row = cur.fetchone()
        return int(row[0]) if row and row[0] is not None else None
    except Exception:  # noqa: BLE001 - 权限不足时不阻断预览
        return None
