"""执行任意 SQL 脚本（仅限「允许执行 SQL」被显式勾选的连接）。

这是本服务里唯一能改动数据库结构的入口，因此设计上刻意保守：

1. **授权在连接层**：`data_connection.allow_execute` 必须为真，默认关闭。
   即使拿到 API，没有这个开关也执行不了。
2. **只走一个连接**：脚本按 `;` 拆成多条依次执行，任一失败即回滚并返回错误，
   避免出现"改了一半"的库。
3. **结果有上限**：单次最多返回 `MAX_RESULT_ROWS` 行，防止 `SELECT *` 把内存吃干。
4. **记录耗时**：每条语句与总耗时都返回，便于定位慢脚本。

注意：这里**不做关键字过滤**——调用方已明确授权执行任意 SQL（含 DDL），
再过滤关键字只会让人误解"能执行"的范围。安全边界就是那个勾选框。
"""

from __future__ import annotations

import logging
import time
from typing import Any

from ..db import connection as DB
from ..db import dialect

log = logging.getLogger("datacentor.sqlexec")
from ..errors import AppError

MAX_RESULT_ROWS = 500


def split_statements(sql: str) -> list[str]:
    """把脚本按 `GO` 拆成批次（与数据库类型无关）。

    旧实现按分号拆，见 split_statements_by_db 的说明——现在这里只是
    非 SQLite 的入口，保留旧名字避免外部调用方改动。
    """
    return _split_batches(sql)


def split_statements_by_db(sql: str, db_type: str) -> list[str]:
    """按数据库类型把脚本拆成「一次 ``cursor.execute`` 能发出去的一条」。

    为什么必须区分类型：

    - **SQL Server / MySQL**：整段作为一个批次发（只按 ``GO`` 切）。
      SQL Server 里 ``DECLARE @t TABLE (...); INSERT ...; SELECT ...``
      必须同批次；MySQL 驱动一次也只认一条语句。
    - **SQLite**：驱动的 ``cursor.execute()`` **一次只接受一条语句**，
      多条就报 ``You can only execute one statement at a time.``（实测踩过）。
      ``executescript`` 又不能用（它自带隐式 COMMIT，事务边界会被打乱），
      所以按 ``;`` 逐条切开、逐条执行，事务仍由上层控制。

    分号切分本身是"懂 SQL 字面量"的：字符串、注释、``BEGIN ... END``
    触发器体里的分号都不会被误切。
    """
    if db_type == dialect.SQLITE:
        return _split_semicolons(sql)
    return _split_batches(sql)


def _split_semicolons(sql: str) -> list[str]:
    """按分号把脚本切成单条语句（只给 SQLite 用）。

    规则与真库的解析保持一致：
    - 字符串 `'...'` / `"..."` / `` `...` `` 与 `[...]` 标识符里的分号不算；
    - `--` 行注释、`/* */` 块注释里的分号不算；
    - **触发器**：`CREATE TRIGGER ... BEGIN ... END;` 的体内可以有分号，
      所以要跟踪 `BEGIN`/`END` 嵌套深度，深度 > 0 时不分切
      （`CASE ... END` 只压不弹，不会把深度弄错）。

    空语句（连续 `;;`）直接丢弃。
    """
    text = (sql or "").strip()
    if not text:
        return []

    statements: list[str] = []
    buf: list[str] = []
    depth = 0          # BEGIN...END 嵌套深度
    cases = 0          # 尚未闭合的 CASE 个数
    i, n = 0, len(text)

    def _word_at(pos: int) -> tuple[str, int]:
        j = pos
        while j < n and (text[j].isalnum() or text[j] == "_"):
            j += 1
        return text[pos:j].upper(), j

    def _starts_word(pos: int) -> bool:
        """text[pos] 前面是不是「分隔符」——只有这种位置才可能是 SQL 关键字。

        看原始文本而不是上一个循环分支留下的状态：行注释、块注释、字符串
        这些分支会一次吃掉一大段并 `continue`，用状态码会漏掉紧随其后的换行。
        """
        if pos == 0:
            return True
        prev = text[pos - 1]
        return prev.isspace() or prev in "(,=<>[];"

    while i < n:
        ch = text[i]

        if text.startswith("--", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            buf.append(text[i:j])
            i = j
            continue

        if text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            buf.append(text[i:j])
            i = j
            continue

        if ch == "[":
            j = text.find("]", i + 1)
            j = n if j < 0 else j + 1
            buf.append(text[i:j])
            i = j
            continue

        if ch in ("'", '"', "`"):
            quote = ch
            start = i
            i += 1
            while i < n:
                if text[i] == quote:
                    if i + 1 < n and text[i + 1] == quote:   # '' 或 "" 转义
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            buf.append(text[start:i])
            continue

        if (ch.isalpha() or ch == "_") and _starts_word(i):
            word, after = _word_at(i)
            if word == "BEGIN":
                depth += 1
            elif word == "CASE":
                cases += 1
            elif word == "END":
                # `CASE ... END` 与 `BEGIN ... END` 都以 END 结尾，先收 CASE：
                # 否则 `CASE WHEN x IS NULL THEN 1 ELSE x END;` 里的 END
                # 会把触发器体的 BEGIN 提前闭合，主体的分号就被误切了。
                if cases > 0:
                    cases -= 1
                elif depth > 0:
                    depth -= 1
            buf.append(text[i:after])
            i = after
            continue

        if ch == ";" and depth == 0:
            piece = "".join(buf).strip()
            if piece:
                statements.append(piece)
            buf = []
            i += 1
            continue

        buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        statements.append(tail)
    return statements


def _split_batches(sql: str) -> list[str]:
    """把脚本拆成可以直接发给驱动的**批次**。

    关键：**按 `GO` 拆，不按分号拆**。

    SQL Server 里分号只是语句分隔符，`DECLARE @t TABLE (...)` 声明的变量
    在**整个批次**内都有效；而 `GO` 是客户端批次分隔符，过了 `GO` 变量才失效。
    之前按分号拆成多条逐个执行，等于把每个分号当成了新的批次，
    于是 `DECLARE @库存表 ...; INSERT INTO @库存表 ...` 会报
    「必须声明表变量 "@库存表"」（实测踩过）。

    所以：把整段脚本作为一个批次发出（其中可以有多条语句、变量、临时表），
    只在 `GO`（单独成行）处切开。字符串/注释里的 `GO` 不算。

    好处还在于：`INSERT ... EXEC 存储过程` 这种语法**必须**在同一批次里，
    按分号拆根本不可能执行。
    """
    text = (sql or "").strip()
    if not text:
        return []

    batches: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(text)
    line_start = True       # 当前位置是否处于行首（GO 必须单独成行）
    while i < n:
        ch = text[i]

        # 行注释：整行跳过
        if text.startswith("--", i) or ch == "#":
            j = text.find("\n", i)
            j = n if j < 0 else j
            buf.append(text[i:j])
            i = j
            continue

        # 块注释：原样保留，内部的分号/GO 都不算
        if text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            buf.append(text[i:j])
            i = j
            continue

        # 字符串：原样保留
        if ch in ("'", '"', "`"):
            quote = ch
            start = i
            i += 1
            while i < n:
                if text[i] == "\\":
                    i += 2
                    continue
                if text[i] == quote:
                    if i + 1 < n and text[i + 1] == quote:   # '' 转义
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            buf.append(text[start:i])
            line_start = False
            continue

        # GO：必须独占一行（允许前后空白）
        if line_start and ch in ("G", "g") and text[i:i + 2].upper() == "GO":
            after = i + 2
            rest_of_line = text[after:text.find("\n", after) if text.find("\n", after) >= 0 else n]
            if rest_of_line.strip() == "" and (after >= n or text[after] in " \t\r\n"):
                piece = "".join(buf).strip()
                if piece:
                    batches.append(piece)
                buf = []
                i = text.find("\n", after)
                i = n if i < 0 else i + 1
                line_start = True
                continue

        if ch == "\n":
            line_start = True
        elif ch not in " \t\r":
            line_start = False
        buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        batches.append(tail)
    return batches


def _type_of(description: Any) -> str:
    """从 cursor.description 的一项里取出列类型名。

    DB-API 的 description 是 7 元组，第 2 项是「类型码」：
      - pyodbc：Python 类型（int/float/str/bytes/Decimal/datetime…）
      - pymysql：整数常量（3=LONG, 253=VAR_STRING, 246=NEWDECIMAL…）
      - sqlite3：通常为 None
    取不到的返回空串，前端会保守地按"不确定"处理（不加分隔）。
    """
    code = description[1] if len(description) > 1 else None
    if code is None:
        return ""
    # pyodbc 给的是 Python 类型
    if isinstance(code, type):
        return code.__name__
    # pymysql 给的是整数码，转成常见类型名
    _PYMYSQL = {
        0: "DECIMAL", 1: "TINYINT", 2: "SMALLINT", 3: "INT", 4: "FLOAT",
        5: "DOUBLE", 8: "BIGINT", 10: "DATE", 12: "DATETIME", 246: "DECIMAL",
        249: "BLOB", 250: "MEDIUMBLOB", 251: "LONGBLOB", 252: "BLOB",
        253: "VARCHAR", 254: "CHAR",
    }
    if isinstance(code, int) and code in _PYMYSQL:
        return _PYMYSQL[code]
    return str(code)


def _cell(value: Any) -> Any:
    """把结果集里的值转成可 JSON 序列化的形式。"""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    # decimal / date / datetime / bytes 等交给 str，避免 FastAPI 序列化失败
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<{len(bytes(value))} bytes>"
    try:
        return str(value)
    except Exception:  # noqa: BLE001
        return None


def execute_script(
    config: dict | None,
    sql: str,
    *,
    max_rows: int = MAX_RESULT_ROWS,
) -> dict:
    """执行一段 SQL 脚本，返回每条语句的结果。

    返回结构：
        {
          "success": bool,
          "db_type": ...,
          "elapsed_ms": int,
          "statement_count": int,
          "results": [ {index, sql, kind, row_count|columns|rows, elapsed_ms}, ... ]
        }
    出错时抛 AppError(400/500, SQL_EXEC_FAILED)，details 里带已执行的语句序号。
    """
    if not config:
        raise AppError(400, "CONNECTION_NOT_CONFIGURED", "尚未配置数据库连接")

    # 授权校验：这是唯一的安全闸门，务必在取连接之前完成
    if not int(config.get("allow_execute") or 0):
        raise AppError(
            403,
            "EXECUTE_NOT_ALLOWED",
            f"连接「{config.get('name') or ''}」未开启「允许执行 SQL」。"
            "请在「数据库连接」页勾选该选项后再试。",
        )

    db_type = dialect.db_type_of(config)
    # 拆法因库而异：SQLite 的驱动一次只吃一条语句，必须按分号切；
    # SQL Server / MySQL 整批发出（见 split_statements_by_db）。
    statements = split_statements_by_db(sql, db_type)
    if not statements:
        raise AppError(400, "EMPTY_SQL", "请输入要执行的 SQL")

    results: list[dict] = []
    started = time.perf_counter()

    with DB.connection_scope(config) as conn:
        # SQLite 是 autocommit 连接；SQL Server / MySQL 用显式提交，出错回滚
        try:
            conn.autocommit = False
        except Exception:  # noqa: BLE001 - 部分驱动不支持属性赋值
            pass

        # SQL Server：关掉「影响 N 行」这类计数消息。
        # 不关的话，存储过程内部一旦有 UPDATE/INSERT，第一个结果集就是
        # 「(242 rows affected)」——它没有列，会被判定成"执行类"语句，
        # 真正的 SELECT 结果丢在后面的结果集里，用户看到的就是"没有任何返回内容"
        # （实测：EXEC 实时库存 明明返回 821 行数据）。
        _prepare_session(conn, db_type)

        try:
            for index, statement in enumerate(statements, start=1):
                item = _run_one(conn, statement, index, db_type, max_rows)
                results.append(item)
            try:
                conn.commit()
            except Exception:  # noqa: BLE001 - 只读语句无需提交
                pass
        except AppError:
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            raise
        except Exception as exc:  # noqa: BLE001
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            raise AppError(
                500,
                "SQL_EXEC_FAILED",
                f"第 {len(results) + 1} 条语句执行失败：{dialect.classify_error(exc, db_type)}",
                {"executed": len(results)},
            ) from exc

    elapsed = int((time.perf_counter() - started) * 1000)
    has_rows = any(r.get("kind") == "query" for r in results)
    return {
        "success": True,
        "db_type": db_type,
        "connection": config.get("name"),
        "elapsed_ms": elapsed,
        "statement_count": len(statements),
        "has_rows": has_rows,
        "results": results,
    }


def _prepare_session(conn, db_type: str) -> None:
    """执行脚本前设置会话级选项（目前没有必须设置的，保留钩子）。

    **不要在这里发 `SET NOCOUNT ON`**。
    当初加它是为了解决"存储过程返回数据丢失"，但实测它本身会引入更严重的问题：
    在 pyodbc 下，`SET NOCOUNT ON` 之后执行
    `DECLARE @t TABLE(...); INSERT INTO @t EXEC 存储过程 ...`
    会报「将截断字符串或二进制数据 (8152)」/「连接繁忙」——同一个脚本
    在没设 NOCOUNT 的连接上跑得好好的。

    真正解决"结果丢失"的是 `_run_one` 里**遍历所有结果集**：
    没有列的结果集（DML 计数）跳过，取第一个有列的。
    """
    return


def _run_one(conn, statement: str, index: int, db_type: str, max_rows: int) -> dict:
    """执行单条语句。有结果集则返回列与行，否则返回受影响行数。"""
    cursor = conn.cursor()
    t0 = time.perf_counter()
    try:
        # MySQL 驱动要求占位符为 %s；这里脚本原样执行，只需处理 % 转义
        cursor.execute(DB.sql_text(statement, db_type))
    except Exception as exc:  # noqa: BLE001
        raise AppError(
            400,
            "SQL_EXEC_FAILED",
            f"第 {index} 条语句执行失败：{dialect.classify_error(exc, db_type)}",
            {"statement": statement[:200], "executed": index - 1},
        ) from exc

    item: dict[str, Any] = {
        "index": index,
        "sql": statement[:500],
    }

    # **遍历所有结果集**，取第一个带列的。
    #
    # 一个批次里可能返回多个结果集，前几个常常没有列：
    #   - `SET NOCOUNT OFF` 时每条 DML 都会产生一个「影响 N 行」的结果集；
    #   - 即使是 `SET NOCOUNT ON`，`DECLARE @t TABLE (...); INSERT ... EXEC ...; SELECT ...`
    #     这类脚本，第一个结果集仍是空的，真正的 SELECT 在第二个。
    # 只看第一个的话，用户会看到"影响 — 行"、数据表不出现（实测踩过）。
    query_item: dict[str, Any] | None = None
    affected_total: int | None = None
    seen = 0
    while True:
        seen += 1
        if cursor.description:
            # 有列 → 这就是用户要的数据，读它
            columns = [str(d[0]) for d in cursor.description]
            # 列类型：前端用它决定显示格式（文本列即使值是纯数字也不能加千位分隔，
            # 否则「规格型号 60172302」会被显示成「60,172,302」——实测踩过）。
            column_types = [_type_of(d) for d in cursor.description]
            raw = cursor.fetchmany(max_rows + 1)
            truncated = len(raw) > max_rows
            rows = [
                {columns[i]: _cell(v) for i, v in enumerate(row)}
                for row in raw[:max_rows]
            ]
            query_item = {
                "columns": columns,
                "column_types": column_types,
                "rows": rows,
                "row_count": len(rows),
                "truncated": truncated,
            }
            break
        # 无列 → 累加受影响行数，继续找下一个结果集
        rc = getattr(cursor, "rowcount", -1)
        if isinstance(rc, int) and rc >= 0:
            affected_total = (affected_total or 0) + rc
        # sqlite3 的游标**根本没有 nextset()**（只有同步扩展里才有，
        # 标准库里没有）。attribute 不存在就直接收工，别把它当成执行错误——
        # 否则一条 INSERT/UPDATE 都会报「'sqlite3.Cursor' object has no
        # attribute 'nextset'」（实测踩过）。
        if not hasattr(cursor, "nextset"):
            break
        try:
            if not cursor.nextset():
                break
        except Exception as exc:  # noqa: BLE001
            # 只有"驱动不支持多结果集"才安静退出。
            # **其余错误必须抛出**：像 8152「将截断字符串」正是发生在
            # 推进到下一个结果集的时刻，吞掉它会让用户只看到空结果、
            # 完全不知道真正的错误是什么（实测踩过）。
            if type(exc).__name__ in ("NotSupportedError", "NotSupported", "AttributeError"):
                break
            raise AppError(
                400,
                "SQL_EXEC_FAILED",
                f"第 {index} 条语句执行失败：{_error_text(exc, db_type)}",
                {"statement": statement[:200], "executed": index},
            ) from exc

    if query_item is not None:
        item.update({"kind": "query", **query_item})
    else:
        item.update({"kind": "execute", "affected": affected_total})
    item["result_sets"] = seen

    # 数据库返回的「消息」也要带上：SQL Server 的
    # `SET STATISTICS TIME ON` 计时、PRINT 输出、警告都走这里，
    # 不读 `cursor.messages` 的话用户完全看不到（实测：统计信息被静默丢弃）。
    messages = _read_messages(cursor)
    if messages:
        item["messages"] = messages

    item["elapsed_ms"] = int((time.perf_counter() - t0) * 1000)
    return item


def _error_text(exc: Exception, db_type: str) -> str:
    """把驱动异常转成可读信息（优先用方言的归类，退回原始文本）。"""
    try:
        return dialect.classify_error(exc, db_type)
    except Exception:  # noqa: BLE001
        return str(exc)


def _read_messages(cursor) -> list[str]:
    """读取驱动收集的消息（SQL Server 的 PRINT / STATISTICS / 警告）。

    pyodbc 把它挂在 `cursor.messages`，形如 [(状态, 文本), ...]；
    其它驱动可能没有这个属性，取不到就返回空列表。
    """
    raw = getattr(cursor, "messages", None)
    if not raw:
        return []
    out: list[str] = []
    try:
        for entry in raw:
            if isinstance(entry, (tuple, list)) and len(entry) >= 2:
                text = str(entry[1]).strip()
            else:
                text = str(entry).strip()
            if text:
                out.append(text)
    except Exception:  # noqa: BLE001 - 消息读取失败不能影响结果返回
        return []
    return out


def catalog(config: dict | None) -> dict:
    """列出该连接下可用于补全的表、视图与列。

    供前端脚本框做 Tab 补全；只读操作，不需要 allow_execute 授权
    （能看到表名不等于能改数据）。
    """
    if not config:
        raise AppError(400, "CONNECTION_NOT_CONFIGURED", "尚未配置数据库连接")

    db_type = dialect.db_type_of(config)
    objects: list[dict] = []
    with DB.connection_scope(config) as conn:
        for obj in DB.fetch_objects(conn, config, ("U", "V")) or []:
            if not isinstance(obj, dict):
                continue
            name = obj.get("qualified") or obj.get("name")
            if not name:
                continue
            # kind：SQL Server 给的是 U/V，MySQL 给的是表单类型字符串
            raw_kind = str(obj.get("kind") or obj.get("type") or "").upper()
            if raw_kind in ("U", "BASE TABLE"):
                kind = "table"
            elif raw_kind in ("V", "VIEW"):
                kind = "view"
            else:
                kind = "table"
            try:
                cols = DB.fetch_columns(conn, config, name) or []
            except Exception:  # noqa: BLE001 - 单个对象取列失败不影响整体
                cols = []
            objects.append(
                {
                    "name": name,
                    "kind": kind,
                    "columns": [c.get("name") for c in cols if c.get("name")],
                    # 列类型：给 AI 判断"哪列能做日期运算"用。
                    # 没有类型时模型会把 varchar 的「月份」当日期用（实测踩过）。
                    "column_types": {
                        c.get("name"): str(c.get("type_name") or c.get("type") or "")
                        for c in cols
                        if c.get("name")
                    },
                }
            )

    routines = _fetch_routines(config, db_type)
    return {
        "success": True,
        "db_type": db_type,
        "objects": objects,
        "routines": routines,
    }


# 各数据库里"函数/存储过程"的系统目录查询。
# 只取名字 + 参数，不取定义正文（定义动辄上千字符，对生成 SQL 没帮助）。
_ROUTINE_SQL = {
    dialect.SQLSERVER: """
        SELECT o.name,
               TYPE_NAME(pa.user_type_id) AS param_type,
               pa.name AS param_name,
               pa.is_output,
               CASE o.type WHEN 'P' THEN 'procedure'
                           WHEN 'FN' THEN 'function'
                           WHEN 'IF' THEN 'function'
                           WHEN 'TF' THEN 'function'
                           ELSE 'other' END AS kind,
               CASE o.type WHEN 'IF' THEN 'table'
                           WHEN 'TF' THEN 'table'
                           ELSE 'scalar' END AS returns
        FROM sys.objects o
        LEFT JOIN sys.parameters pa ON pa.object_id = o.object_id
        WHERE o.type IN ('P', 'FN', 'IF', 'TF')
        ORDER BY o.name, pa.parameter_id
    """,
    dialect.MYSQL: """
        SELECT r.ROUTINE_NAME AS name,
               p.DATA_TYPE AS param_type,
               p.PARAMETER_NAME AS param_name,
               0 AS is_output,
               LOWER(r.ROUTINE_TYPE) AS kind,
               'scalar' AS returns
        FROM information_schema.ROUTINES r
        LEFT JOIN information_schema.PARAMETERS p
               ON p.SPECIFIC_NAME = r.SPECIFIC_NAME
              AND p.ROUTINE_SCHEMA = r.ROUTINE_SCHEMA
        WHERE r.ROUTINE_SCHEMA = DATABASE()
        ORDER BY r.ROUTINE_NAME, p.ORDINAL_POSITION
    """,
}


def _fetch_routines(config: dict | None, db_type: str) -> list[dict]:
    """读取该库的存储过程与函数（名字 + 参数）。

    只读操作，不需要 allow_execute 授权。取不到就返回空列表——
    不是所有数据库/账号都能看到这些目录（SQLite 根本没有存储过程）。
    """
    sql = _ROUTINE_SQL.get(db_type)
    if not sql:
        return []

    out: dict[str, dict] = {}
    try:
        with DB.connection_scope(config) as conn:
            cursor = conn.cursor()
            cursor.execute(DB.sql_text(sql, db_type))
            rows = cursor.fetchall()
    except Exception as exc:  # noqa: BLE001 - 看不到目录不算错误
        log.info("读取存储过程/函数失败（%s）：%s", db_type, exc)
        return []

    for row in rows:
        name = str(row[0] or "").strip()
        if not name:
            continue
        param_type = str(row[1] or "").strip()
        param_name = str(row[2] or "").strip()
        is_output = bool(row[3])
        kind = str(row[4] or "").strip().lower()
        returns = str(row[5] or "scalar").strip().lower()

        item = out.get(name)
        if item is None:
            item = {
                "name": name,
                "kind": kind,            # procedure / function
                "returns": returns,      # scalar / table
                "params": [],
            }
            out[name] = item
        # 返回值那一行在 SQL Server 里参数名是空串，跳过
        if param_name and not is_output:
            item["params"].append({"name": param_name, "type": param_type})

    return sorted(out.values(), key=lambda x: (x["kind"], x["name"]))
