"""SQL 视图（临时查询）的安全检查与列解析辅助。

SQL 视图允许用户直接录入一句 SELECT，因此有两条底线：

1. **只读**：内部会被拼进 FROM 子句当派生表执行，绝不能让写语句跑起来。
   这里做两层：
   - 关键字检测（先剥掉注释与字符串字面量，避免 `WHERE 备注='delete'` 被误伤）；
   - 只允许 SELECT / WITH 开头。
2. **可运行**：保存时执行一次 `LIMIT 0` 探测列名，顺便验证 SQL 没写错。
"""

from __future__ import annotations

import re

from ..errors import AppError

# 会改数据或改结构的关键字。注意必须带词边界，避免误伤列名。
_FORBIDDEN = re.compile(
    r"\b("
    r"INSERT|UPDATE|DELETE|MERGE|REPLACE|"
    r"DROP|ALTER|TRUNCATE|CREATE|RENAME|"
    r"GRANT|REVOKE|"
    r"EXEC|EXECUTE|CALL|"
    r"OUTFILE|DUMPFILE|LOAD_FILE|LOAD\s+DATA|"
    r"INTO"
    r")\b",
    re.IGNORECASE,
)

MAX_SQL_LEN = 20000


def strip_literals_and_comments(sql: str) -> str:
    """去掉注释与字符串字面量，只留下「会被数据库执行」的结构部分。

    这样后续的关键字检测才不会把 `WHERE 备注 = 'delete test'` 里的 delete
    当成真实的关键字。同时，注释里的内容本来也不会执行。
    """
    out: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        # 行注释：-- 到行尾（MySQL 也认 #）
        if sql.startswith("--", i) or sql[i] == "#":
            j = sql.find("\n", i)
            i = n if j < 0 else j
            out.append(" ")
            continue
        # 块注释：/* ... */
        if sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            i = n if j < 0 else j + 2
            out.append(" ")
            continue
        ch = sql[i]
        # 字符串字面量：'...' 或 "..."（支持 '' 双写转义）
        if ch in ("'", '"'):
            quote = ch
            i += 1
            while i < n:
                if sql[i] == "\\":
                    i += 2
                    continue
                if sql[i] == quote:
                    if i + 1 < n and sql[i + 1] == quote:
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            out.append(" '' ")
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def check_readonly(sql: str) -> str:
    """校验 SQL 可作为只读视图使用，返回规范化后的语句（去首尾空白与末尾分号）。

    不合法时抛 AppError(400, BAD_SQL_VIEW)。
    """
    text = (sql or "").strip()
    if not text:
        raise AppError(400, "EMPTY_SQL", "请输入一句查询语句")
    if len(text) > MAX_SQL_LEN:
        raise AppError(400, "SQL_TOO_LONG", f"SQL 过长（超过 {MAX_SQL_LEN} 字符）")

    # 允许末尾一个分号，其余分号一律视为多语句
    body = text.rstrip()
    if body.endswith(";"):
        body = body[:-1].rstrip()

    cleaned = strip_literals_and_comments(body)

    if ";" in cleaned:
        raise AppError(
            400,
            "BAD_SQL_VIEW",
            "只支持单条查询语句，不能包含分号分隔的多条语句",
        )

    head = cleaned.lstrip()
    if not re.match(r"^(SELECT|WITH)\b", head, re.IGNORECASE):
        raise AppError(
            400,
            "BAD_SQL_VIEW",
            "只能录入以 SELECT 或 WITH 开头的查询语句（该视图只读）",
        )

    hit = _FORBIDDEN.search(cleaned)
    if hit:
        raise AppError(
            400,
            "BAD_SQL_VIEW",
            f"查询语句里出现了不允许的关键字「{hit.group(0).upper()}」——该视图只读",
        )

    return body


def first_line(sql: str, width: int = 60) -> str:
    """取首行做展示用。"""
    line = (sql or "").strip().splitlines()[0] if (sql or "").strip() else ""
    return line[:width] + ("…" if len(line) > width else "")


_AGG_RE = re.compile(r"\b(SUM|AVG|COUNT|MIN|MAX)\s*\(", re.IGNORECASE)
_ORDER_BY_RE = re.compile(r"\bORDER\s+BY\b", re.IGNORECASE)
_GROUP_BY_RE = re.compile(r"\bGROUP\s+BY\b", re.IGNORECASE)


def fix_illegal_order_by(sql: str) -> tuple[str, str]:
    """修正「聚合查询按未聚合列排序」这类必然报错的写法。

    典型错法（模型常犯）：
        SELECT SUM(金额) FROM 表 WHERE ... ORDER BY 开票日期 DESC
    单个聚合查询只返回一行，排序毫无意义，但数据库直接报错：
        「ORDER BY 列 xxx 无效，因为该列没有包含在聚合函数或 GROUP BY 中」

    **只在确定安全时才改**：整条语句是"纯聚合、无 GROUP BY"的单行查询时，
    把末尾的 ORDER BY 整段去掉。有 GROUP BY（多行结果）时不动——
    那按分组列排序是合法的。

    @return (修正后的 SQL, 说明)。没有改动时说明为空串。
    """
    text = (sql or "").strip()
    if not text or ";" in text.rstrip(";"):
        return sql, ""
    if not _AGG_RE.search(text) or _GROUP_BY_RE.search(text):
        return sql, ""      # 非聚合，或有分组（多行），不改
    m = _ORDER_BY_RE.search(text)
    if not m:
        return sql, ""
    # 单个聚合 + ORDER BY：去掉 ORDER BY 及之后内容
    fixed = text[: m.start()].rstrip()
    return fixed, "已去掉多余的 ORDER BY（单个聚合查询只返回一行，排序无意义且会报错）"


def probe_columns(conn, sql: str, db_type: str) -> list[str]:
    """执行一句 `SELECT ... LIMIT 0`，返回列名。

    不解析 SQL 文本——直接问数据库「这一句会返回哪些列」，最可靠，
    三种库都支持（SQL Server 用 TOP 0，MySQL/SQLite 用 LIMIT 0）。

    sql 必须已经过 check_readonly()。
    """
    from .sqlbuilder import _split_cte_head

    head, body = _split_cte_head(sql)
    if db_type == "sqlserver":
        wrapped = f"SELECT TOP 0 * FROM ({body}) AS __v"
    else:
        wrapped = f"SELECT * FROM ({body}) AS __v LIMIT 0"
    # CTE 头必须在整条语句最前面，不能塞进 FROM
    statement = (head + " " + wrapped).strip() if head else wrapped

    try:
        cursor = conn.cursor()
        cursor.execute(statement)
        description = cursor.description or []
    except Exception as exc:  # noqa: BLE001 - 任何语法/权限错误都反馈给用户
        from ..db import dialect

        raise AppError(
            400,
            "BAD_SQL_VIEW",
            f"查询语句无法执行：{dialect.classify_error(exc, db_type)}",
        ) from exc

    columns = [str(d[0]) for d in description if d and d[0]]
    if not columns:
        raise AppError(400, "BAD_SQL_VIEW", "查询语句没有解析出任何列")
    return columns
