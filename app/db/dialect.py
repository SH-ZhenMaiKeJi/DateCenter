"""SQL 方言层：同一套业务接口，三种数据库各按自己的语法生成 SQL。

支持三种连接类型（data_connection.db_type）：

===========  ==========  ==============================================
db_type       数据库       说明
===========  ==========  ==============================================
sqlserver     SQL Server   pyodbc + DBUtils 连接池
mysql         MySQL        pymysql（未安装时给出安装提示）
sqlite        SQLite       文件数据库，由数据中心托管，用户上传文件
===========  ==========  ==============================================

三条硬性纪律（与 SQL Server 单库时代一致，只是改为按方言取值）：
1. 标识符一律先经白名单校验再转义：
   - SQL Server `[列名]`，`]` → `]]`；
   - MySQL / SQLite 反引号 `` `列名` ``，反引号 → 双写；
2. 值一律走占位符：
   - pyodbc（ODBC）与 pymysql 只认位置占位符 `?`；
   - sqlite3 模块只认 `?`（不支持 `%s`）。
   因此三种库统一用 `?`，ParamBag 不需要分支；
3. 分页写法不同：
   - SQL Server `OFFSET ? ROWS FETCH NEXT ? ROWS ONLY`；
   - MySQL / SQLite `LIMIT ? OFFSET ?`。

业务接口（/api/query、/api/save、/api/delete）本身**不区分数据库类型**，
前端调用的仍然是那三个接口；差异全部收敛在本文件与各 db_* 适配模块里。
"""

from __future__ import annotations

import datetime as _dt
import decimal
import sqlite3
from typing import Any

from ..errors import AppError

# 连接类型常量。字符串同时是 data_connection.db_type 的取值。
SQLSERVER = "sqlserver"
MYSQL = "mysql"
SQLITE = "sqlite"

DB_TYPES = (SQLSERVER, MYSQL, SQLITE)

# 文件型数据库：数据就是用户上传的那个文件
FILE_DB_TYPES = (SQLITE,)

DB_TYPE_LABELS = {
    SQLSERVER: "SQL Server",
    MYSQL: "MySQL",
    SQLITE: "SQLite（文件数据库）",
}

# SQLite 配置文件后缀（用户上传时必须核对，防止传错文件后覆盖原始文件）
SQLITE_SUFFIXES = (".db", ".sqlite", ".sqlite3", ".db3", ".s3db", ".sl3")

# ---------------------------------------------------------------- 标识符

# 各库标识符的最大长度（超长直接拒绝，避免静默被截断后查错对象）
_MAX_IDENT_LEN = {SQLSERVER: 128, MYSQL: 64, SQLITE: 255}


def db_type_of(config: dict | None) -> str:
    """从连接配置里取类型。老配置没有这一列，一律视为 SQL Server。"""
    if not config:
        return SQLSERVER
    value = str(config.get("db_type") or "").strip().lower()
    if value in DB_TYPES:
        return value
    # 老配置（升级前保存的）没有 db_type 列，历史上一律是 SQL Server
    return SQLSERVER


def is_file_db(config: dict | None) -> bool:
    return db_type_of(config) in FILE_DB_TYPES


def quote_ident(name: str, db_type: str = SQLSERVER) -> str:
    """标识符转义。name 必须先经过可读字段白名单校验。"""
    text = str(name)
    if db_type in (MYSQL, SQLITE):
        return "`" + text.replace("`", "``") + "`"
    return "[" + text.replace("]", "]]") + "]"


def claim_ident(name: str) -> str:
    """列名边界校验（注入防线之一）。

    列名来自请求体（where.field / select / orderBy），虽然都会被实体白名单
    过滤，但白名单本身来自配置文件，历史配置可能被手工改成非法内容。

    这里只拦「无论如何都不可能是合法列名」的字符：控制字符、引号、分号、
    反斜杠。方括号与反引号**不拦**——它们是各库的标识符转义符，
    `a]b` / ``a`b`` 这类列名在库里真实存在，由 quote_ident 负责转义
    （`]` → `]]`，反引号 → 双写）。
    """
    text = str(name)
    if not text or not text.strip():
        raise AppError(400, "BAD_COLUMN", "列名为空")
    if any(ord(ch) < 32 for ch in text):
        raise AppError(400, "BAD_COLUMN", f"列名含有控制字符：{text!r}")
    for ch in ('"', "'", ";", "\\", "\u0000"):
        if ch in text:
            raise AppError(
                400, "BAD_COLUMN", f"列名「{text}」含有不允许的字符「{ch}」"
            )
    return text


def quote_object(physical_object: str, db_type: str = SQLSERVER) -> str:
    parts = [p.strip() for p in str(physical_object).split(".") if p.strip()]
    if not parts:
        raise AppError(400, "BAD_PHYSICAL_OBJECT", "物理对象为空")
    limit = _MAX_IDENT_LEN.get(db_type, 128)
    quoted: list[str] = []
    for part in parts:
        if part.startswith("[") and part.endswith("]"):
            quoted.append(part)
            continue
        if part.startswith("`") and part.endswith("`") and len(part) > 1:
            quoted.append(part)
            continue
        if len(part) > limit:
            raise AppError(
                400,
                "BAD_PHYSICAL_OBJECT",
                f"对象名「{part[:40]}…」超过 {limit} 个字符，与数据库限制不符",
            )
        quoted.append(quote_ident(part, db_type))
    return ".".join(quoted)


# ---------------------------------------------------------------- 分页


def page_clause(db_type: str) -> tuple[str, tuple[str, ...]]:
    """分页子句模板 + 参数的绑定顺序。

    返回 (子句模板, 参数名顺序)，模板里用 ``{offset}`` / ``{limit}`` 占位：

    - SQL Server：``OFFSET {offset} ROWS FETCH NEXT {limit} ROWS ONLY``
      绑定顺序 (offset, limit)；
    - MySQL / SQLite：``LIMIT {limit} OFFSET {offset}``
      绑定顺序 **(limit, offset)** —— 与调用方的 offset/limit 入参**相反**。

    首版直接写成 ``LIMIT {limit} OFFSET {offset}`` 却按 (offset, limit) 绑定，
    发出 ``LIMIT 0 OFFSET 10``，第一页拿不到数据。把「模板」与「绑定顺序」
    绑在同一个返回值里，调用方就不可能只改一半。
    """
    if db_type in (MYSQL, SQLITE):
        return (" LIMIT {limit} OFFSET {offset}", ("limit", "offset"))
    return (
        " OFFSET {offset} ROWS FETCH NEXT {limit} ROWS ONLY",
        ("offset", "limit"),
    )


def sample_sql(
    table: str, cols: str, limit: int, db_type: str, order_by: str | None = None
) -> str:
    """取前 N 行的预览语句（三种库写法不同，统一在这里给）。"""
    top = max(int(limit), 0)
    tail = f"{order_by}" if order_by else ""
    if db_type in (MYSQL, SQLITE):
        return f"SELECT {cols} FROM {table}{tail} LIMIT {top}"
    if tail:
        return (
            f"SELECT TOP {top} * FROM (SELECT {cols} FROM {table}{tail}) AS _dc_sample"
        )
    return f"SELECT TOP {top} {cols} FROM {table}"


# ---------------------------------------------------------------- LIKE

# LIKE 的转义符，各库取值不同：
# - SQL Server 用方括号转义（`[%]`），不需要 ESCAPE 子句；
# - MySQL / SQLite 用显式 ESCAPE 子句。
#
# 这里刻意**不用反斜杠**做 ESCAPE 字符，因为它在不同库里写法不一致：
#   MySQL 的字符串字面量里反斜杠本身要转义，必须写成 ESCAPE '\\'；
#   SQLite 要求 ESCAPE 后恰好一个字符，写成 ESCAPE '\' 才合法。
# 同一个反斜杠在两种库上生成两种文本，极易出错（首版就踩了这个坑：
# MySQL 下 ESCAPE '\' 会把结尾引号转义掉，报 1064 语法错误）。
# 改用反斜杠/百分号/下划线都不会出现在模式里的 `!`，三种库写法完全一致。
_LIKE_ESCAPE = {MYSQL: "!", SQLITE: "!"}

# SQL Server 用方括号转义，没有 ESCAPE 子句
_SQLSERVER_NO_ESCAPE = True


def escape_like(text: str, db_type: str) -> str:
    """转义 LIKE 通配符，让用户传的字面 % _ 不被当成模式。"""
    raw = str(text)
    if db_type == SQLSERVER:
        return raw.replace("[", "[[]").replace("%", "[%]").replace("_", "[_]")
    escape = _LIKE_ESCAPE.get(db_type, "!")
    return (
        raw.replace(escape, escape + escape)
        .replace("%", escape + "%")
        .replace("_", escape + "_")
    )


def like_suffix(db_type: str) -> str:
    """ESCAPE 子句。

    转义符固定为 `!`：它既不是 LIKE 的通配符，也不需要在任何库里做
    字符串字面量转义，所以三种库生成的文本完全一致，不会因写法差异踩坑。
    """
    if db_type == SQLSERVER:
        return ""
    escape = _LIKE_ESCAPE.get(db_type, "!")
    return f" ESCAPE '{escape}'"


# ---------------------------------------------------------------- 值转换


def _looks_like_datetime_literal(value: str) -> bool:
    """`2026-11-17I10:22:31` / `2026-11-17 10:22:31` / `2026-11-17` 这类字面量。"""
    text = value.strip()
    if len(text) < 8 or text[4:5] != "-" or text[7:8] != "-":
        return False
    return text[:4].isdigit()


def to_sqlite_value(value: Any) -> Any:
    """把参数规整成 sqlite3 认识的值。

    sqlite3 的默认适配器只认 storage class，送 Decimal / datetime 会抛
    "Error binding parameter"，所以在这里统一转：
    - Decimal → str（与 SQL Server 输出保持"金额是字符串"的同一口径）；
    - datetime/date/time → 文本（ISO 格式，可直接与字符串日期比较）。
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, decimal.Decimal):
        return format(value, "f")
    if isinstance(value, _dt.datetime):
        return value.isoformat(sep=" ", timespec="seconds")
    if isinstance(value, (_dt.date, _dt.time)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray, memoryview)):
        return sqlite3.Binary(bytes(value))
    if isinstance(value, (int, float, str)):
        return value
    if isinstance(value, dict | list | tuple):
        import json

        return json.dumps(value, ensure_ascii=False, default=str)
    return str(value)


def to_mysql_value(value: Any) -> Any:
    """pymysql 能直接处理 datetime / Decimal，只需拦住不认识的类型。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, (int, float, str, decimal.Decimal, _dt.datetime, _dt.date, _dt.time, bytes, bytearray)):
        return value
    if isinstance(value, dict | list | tuple):
        import json

        return json.dumps(value, ensure_ascii=False, default=str)
    return str(value)


def coerce_param(value: Any, db_type: str) -> Any:
    if db_type == SQLITE:
        return to_sqlite_value(value)
    if db_type == MYSQL:
        return to_mysql_value(value)
    return value


def coerce_params(values: list[Any], db_type: str) -> list[Any]:
    if db_type == SQLSERVER:
        return list(values)
    return [coerce_param(v, db_type) for v in values]


# ---------------------------------------------------------------- 异常


def classify_error(exc: Exception, db_type: str) -> str:
    """把驱动异常翻译成用户能看懂的一句话。

    同时做一层「去噪」：pymysql 的异常 str() 形如
    ``(1045, "Access denied for user 'root'@'localhost'")``，直接把整个元组
    贴进提示里可读性差，这里取出错误码与说明文本重新组织。
    """
    text = str(exc)
    lowered = text.lower()
    if db_type == SQLSERVER:
        if "login failed" in lowered or "18456" in text:
            return f"认证失败：{text}"
        if "server not found" in lowered or "could not open a connection" in lowered:
            return f"网络不通或实例名错误：{text}"
        if "timeout" in lowered or "named pipes" in lowered:
            return f"连接超时：{text}"
        if "im002" in lowered or "data source name not found" in lowered:
            return f"ODBC 驱动未安装或名称不对：{text}"
        return text
    if db_type == MYSQL:
        if "no module named" in lowered:
            return mysql_driver_hint()
        code, detail = _mysql_error_parts(exc)
        if code == 1045 or "access denied" in lowered:
            return f"认证失败：用户名或密码不正确（{detail}）"
        if code in (2003, 2002) or "can't connect" in lowered or "timed out" in lowered:
            return (
                f"网络不通或端口错误：连不上 MySQL 服务，请确认服务已启动、"
                f"端口与防火墙设置（{detail}）"
            )
        if code == 1049 or "unknown database" in lowered:
            return f"数据库不存在，请先在 MySQL 中创建该库（{detail}）"
        if code == 1044:
            return f"当前账号无权访问该库（{detail}）"
        if detail:
            return detail
        return text
    # SQLite
    if "unable to open database file" in lowered:
        return f"无法打开数据库文件（路径不存在或无权限）：{text}"
    if "not a database" in lowered or "file is encrypted" in lowered:
        return f"文件不是有效的 SQLite 数据库（或已加密）：{text}"
    return text


def _mysql_error_parts(exc: Exception) -> tuple[int | None, str]:
    """拆出 pymysql 异常的 (错误码, 说明)。

    pymysql 的报错是 2 元组异常，args[0] 是错误码、args[1] 是说明；
    不同版本/不同异常类型也可能只有文本，这里都兜住。
    """
    args = getattr(exc, "args", ()) or ()
    if len(args) >= 2 and isinstance(args[0], int):
        return args[0], str(args[1])
    text = str(exc).strip()
    # 形如 (1045, "...") 的字符串再解析一次
    if text.startswith("(") and ")" in text:
        inner = text[1 : text.rfind(")")]
        head, _, tail = inner.partition(",")
        try:
            return int(head.strip()), tail.strip().strip("\"'")
        except ValueError:
            pass
    return None, text


# ---------------------------------------------------------------- 可选驱动


def mysql_driver_available() -> tuple[bool, str]:
    """MySQL 驱动是否可用。返回 (可用, 缺失原因)。"""
    try:
        import pymysql  # noqa: F401
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)
    return True, ""


def mysql_driver_hint() -> str:
    """缺驱动时给用户的自助提示（含确切命令）。"""
    import sys

    # 用 sys.executable 而不是裸 pip：部署机上常有多个 Python，
    # "pip install" 装进另一个解释器是这类问题的头号原因。
    return (
        "当前 Python 未安装 MySQL 驱动 pymysql。请在服务器上执行：\n"
        f'  "{sys.executable}" -m pip install pymysql\n'
        "安装后需重启 DataCentor 服务生效。"
        "（SQL Server 与 SQLite 不受影响，只在连接 MySQL 时需要该驱动）"
    )


# ---------------------------------------------------------------- 自增检测

_IDENTITY_COLUMN_HINTS = (
    "autoincrement",
    "identity",
    "auto_increment",
    "integer primary key",
)


def column_is_identity(declared_type: str | None, extra: str | None = None) -> bool:
    """按声明类型 / 额外信息判断自增列（SQLite 与 MySQL 通用）。

    - SQLite：`INTEGER PRIMARY KEY`（可带 AUTOINCREMENT）就是 rowid 别名，自增；
    - MySQL：`int ... auto_increment`。
    """
    haystack = " ".join(
        str(x).lower() for x in (declared_type or "", extra or "") if x
    )
    return any(hint in haystack for hint in _IDENTITY_COLUMN_HINTS)
