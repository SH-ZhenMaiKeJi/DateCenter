"""生成 SELECT / INSERT / UPDATE / DELETE（设计方案第六章）。

纪律（三种数据库一致）：
- 表名、列名全部经白名单校验后按方言转义；
- 值全部走参数；
- 未登记列绝不出现。

与「只支持 SQL Server」时相比，本文件只多了三类按方言的分支，
都在 ``app/db/dialect.py`` 里实现：
1. 标识符转义：`[x]` / `` `x` ``；
2. 分页：``OFFSET ? ROWS FETCH NEXT ?`` / ``LIMIT ? OFFSET ?``；
3. 新增后回填联合主键：``OUTPUT INSERTED.x`` / ``LAST_INSERT_ID()`` /
   ``last_insert_rowid()``（见 core/executor.py 与 db/sqlite_file.py）。
"""

from __future__ import annotations

from ..db import dialect
from ..errors import AppError
from .condition import ParamBag, build_where
from .entity import Entity

MAX_PAGE_SIZE = 500
DEFAULT_PAGE_SIZE = 20


def quote_ident(name: str, db_type: str = dialect.SQLSERVER) -> str:
    """标识符转义（按数据库类型）。"""
    return dialect.quote_ident(name, db_type)


def quote_object(physical_object: str, db_type: str = dialect.SQLSERVER) -> str:
    """`库名.架构.表名` → 按方言转义；已带转义符的分段原样保留。"""
    return dialect.quote_object(physical_object, db_type)


def _q(entity: Entity, column: str) -> str:
    """白名单已在 condition 层校验过；这里只按方言转义。"""
    return dialect.quote_ident(dialect.claim_ident(column), entity.db_type)


def _table(entity: Entity) -> str:
    """FROM 子句里的「表」。

    SQL 视图：把用户录的 SELECT 包成派生表，外层照常当表用
    （where / orderBy / select / 分页全部原样生效，无需另写一套逻辑）。

    带 CTE 的语句要特殊处理：`WITH` 只能出现在整条语句的最前面，
    不能放进 FROM 子句。所以这里只返回派生表本身，
    CTE 头由 build_select 提到最外层（见 _cte_head）。
    """
    sql = (entity.sql_text or "").strip()
    if not sql:
        return quote_object(entity.physical_object, entity.db_type)
    _, body = _split_cte_head(sql)
    return f"({body}) AS __v"


def _cte_head(entity: Entity) -> str:
    """SQL 视图带 CTE 时，返回要提到最前面的 `WITH ...` 头（否则空串）。"""
    sql = (entity.sql_text or "").strip()
    if not sql:
        return ""
    head, _ = _split_cte_head(sql)
    return head


def _split_cte_head(sql: str) -> tuple[str, str]:
    """把 `WITH ... <主体 SELECT>` 拆成 (CTE 头, 主体)。

    不解析 SQL 语法，只扫描最外层（括号深度 0）出现的第一个 SELECT 关键字：
    它之前是 CTE 定义，它之后是主体查询。没有 WITH 时返回 ("", 原句)。
    """
    text = sql.strip()
    if not _starts_with_keyword(text, "WITH"):
        return "", text

    depth = 0
    upper = text.upper()
    i = 0
    while i < len(upper):
        ch = text[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and upper.startswith("SELECT", i):
            # 关键字边界：前后不能是标识符字符（排除 SELECTED 这类列名）
            prev = text[i - 1] if i > 0 else " "
            if not (prev.isalnum() or prev == "_"):
                return text[:i].strip(), text[i:].strip()
        i += 1
    # 找不到主体 SELECT（极不寻常）：整体当主体，交给数据库报错
    return "", text


def _starts_with_keyword(sql: str, keyword: str) -> bool:
    """忽略前导空白与注释，判断是否以某关键字开头。"""
    text = sql.lstrip()
    while True:
        if text.startswith("--"):
            nl = text.find("\n")
            if nl < 0:
                return False
            text = text[nl + 1:].lstrip()
            continue
        if text.startswith("/*"):
            end = text.find("*/")
            if end < 0:
                return False
            text = text[end + 2:].lstrip()
            continue
        break
    head = text[: len(keyword)].upper()
    if head != keyword.upper():
        return False
    rest = text[len(keyword): len(keyword) + 1]
    return not rest or not (rest.isalnum() or rest == "_")


def _order_parts(order: str) -> list[tuple[str, str]]:
    result: list[tuple[str, str]] = []
    for part in str(order or "").split(","):
        piece = part.strip()
        if not piece:
            continue
        tokens = piece.split()
        col = tokens[0]
        direction = "DESC" if len(tokens) > 1 and tokens[1].upper() == "DESC" else "ASC"
        result.append((col, direction))
    return result


def build_order_by(
    entity: Entity, order: str | None, all_columns: list[str]
) -> str:
    """构造 ORDER BY。

    规则（设计方案 6.3）：
    - 显式 orderBy 优先，其列必须在可读字段内；
    - 否则用实体默认排序；
    - 再否则用联合主键兜底；
    - SQL 视图：再用「第一列」兜底（省得每配一个临时查询都要写排序）；
    - 都没有 → ORDER_REQUIRED。
    """
    chosen = (order or "").strip() or (entity.default_order or "").strip()
    if chosen:
        pieces = []
        for col, direction in _order_parts(chosen):
            if not entity.is_readable(col):
                from ..errors import field_not_readable

                raise field_not_readable(entity.name, col)
            pieces.append(f"{_q(entity, col)} {direction}")
        if pieces:
            return " ORDER BY " + ", ".join(pieces)

    if entity.has_identity_key:
        return " ORDER BY " + ", ".join(
            f"{_q(entity, c)} ASC" for c in entity.identity_key
        )

    # SQL 视图的兜底：用解析到的第一列。
    # SQL Server 的 OFFSET/FETCH 强制要求 ORDER BY（实测必须），
    # 临时查询场景又不该逼用户每次去配「默认排序」。
    if entity.is_sql_view and entity.readable_columns:
        return " ORDER BY " + f"{_q(entity, entity.readable_columns[0])} ASC"

    raise AppError(
        400,
        "ORDER_REQUIRED",
        f"实体「{entity.name}」没有联合主键也没有默认排序，查询必须显式传 orderBy",
    )


def build_select_columns(entity: Entity, select: list[str] | None) -> str:
    if select:
        for col in select:
            if not entity.is_readable(col):
                from ..errors import field_not_readable

                raise field_not_readable(entity.name, col)
        return ", ".join(_q(entity, c) for c in select)
    if entity.readable_columns:
        return ", ".join(_q(entity, c) for c in entity.readable_columns)
    return "*"


def build_select(
    entity: Entity,
    where: list,
    order_by: str | None,
    select: list[str] | None,
    offset: int | None,
    limit: int | None,
) -> tuple[str, str, ParamBag, ParamBag]:
    """返回 (分页查询 SQL, 总数查询 SQL, 查询参数包, 计数参数包)。

    两个参数包分开：分页 SQL 在 WHERE 之后还追加了分页参数，
    若与计数查询共用同一列表，计数执行时会多出两个参数。
    """
    params = ParamBag(entity.db_type)
    where_sql = build_where(entity, where, params)
    table = _table(entity)
    cols = build_select_columns(entity, select)
    order_sql = build_order_by(entity, order_by, [])

    # SQL 视图带 CTE：WITH 头必须放在整条语句最前面
    prefix = _cte_head(entity)
    base = f"SELECT {cols} FROM {table}{where_sql}{order_sql}"
    if prefix:
        base = prefix + " " + base
    if offset is not None and limit is not None:
        # 子句模板与参数绑定顺序由方言一并给出：MySQL/SQLite 是 LIMIT 在前，
        # 绑定顺序与 offset/limit 入参相反。两者绑在同一个返回值里，
        # 调用方就不可能只改一半（首版正是这里错位，第一页拿到空数据）。
        template, order = dialect.page_clause(entity.db_type)
        values = {"offset": offset, "limit": limit}
        # 占位符都是 "?"，真正决定语义的是 add() 的调用顺序
        for name in order:
            params.add(values[name])
        page_sql = base + template.format(offset="?", limit="?")
    else:
        page_sql = base

    count_params = ParamBag(entity.db_type)
    count_where_sql = build_where(entity, where, count_params)
    count_sql = f"SELECT COUNT(*) AS total FROM {table}{count_where_sql}"
    # 计数查询同样是「FROM 派生表」，带 CTE 时也要把 WITH 头拼在最前
    if prefix:
        count_sql = prefix + " " + count_sql
    return page_sql, count_sql, params, count_params


def build_select_keys(entity: Entity, where: list) -> tuple[str, ParamBag]:
    """按联合主键取行（用于 update / delete）。"""
    params = ParamBag(entity.db_type)
    where_sql = build_where(entity, where, params)
    table = _table(entity)
    cols = ", ".join(_q(entity, c) for c in entity.identity_key)
    sql = f"SELECT {cols} FROM {table}{where_sql}"
    return sql, params


def build_insert(
    entity: Entity, data: dict
) -> tuple[str, ParamBag]:
    """INSERT ... OUTPUT INSERTED.<pk>（仅 SQL Server），一次拿回联合主键。

    MySQL / SQLite 没有 OUTPUT 语法，插入后由执行层再取一次
    （LAST_INSERT_ID() / last_insert_rowid()），接口返回结构完全相同。
    """
    if not data:
        raise AppError(400, "EMPTY_DATA", "没有可写入的字段")
    params = ParamBag(entity.db_type)
    columns = ", ".join(_q(entity, c) for c in data)
    placeholders = ", ".join(params.add(v) for v in data.values())
    table = _table(entity)

    if entity.has_identity_key and entity.db_type == dialect.SQLSERVER:
        output = ", ".join(f"INSERTED.{_q(entity, c)}" for c in entity.identity_key)
        sql = (
            f"INSERT INTO {table} ({columns}) OUTPUT {output} "
            f"VALUES ({placeholders})"
        )
    else:
        sql = f"INSERT INTO {table} ({columns}) VALUES ({placeholders})"
    return sql, params


def build_update(
    entity: Entity, data: dict, where: list
) -> tuple[str, ParamBag]:
    """SET 部分来自 data，WHERE 来自联合主键。"""
    if not data:
        raise AppError(400, "EMPTY_DATA", "没有可更新的字段")
    params = ParamBag(entity.db_type)
    set_sql = ", ".join(f"{_q(entity, c)} = {params.add(v)}" for c, v in data.items())
    where_sql = build_where(entity, where, params)
    table = _table(entity)
    return f"UPDATE {table} SET {set_sql}{where_sql}", params


def build_delete(entity: Entity, where: list) -> tuple[str, ParamBag]:
    params = ParamBag(entity.db_type)
    where_sql = build_where(entity, where, params)
    table = _table(entity)
    return f"DELETE FROM {table}{where_sql}", params


def build_exists(entity: Entity, key_values: dict) -> tuple[str, ParamBag]:
    """按联合主键检查是否已存在。"""
    params = ParamBag(entity.db_type)
    where_sql = " WHERE " + " AND ".join(
        f"{_q(entity, c)} = {params.add(v)}" for c, v in key_values.items()
    )
    table = _table(entity)
    cols = ", ".join(_q(entity, c) for c in entity.identity_key)
    return f"SELECT {cols} FROM {table}{where_sql}", params


def _dedup_key_clause(entity: Entity, key_values: dict, params: ParamBag) -> str:
    """防重键各列的等值条件。

    空值要同时匹配空串与 NULL：同一份数据里「对方账号」可能以
    ``""``（调用方传空串）或缺失（入库为 NULL）两种形态出现，
    只按 ``= ''`` 匹配会漏掉另一种，造成重复入库。
    """
    parts: list[str] = []
    for c, v in key_values.items():
        col = _q(entity, c)
        if isinstance(v, str) and v.strip() == "":
            parts.append(f"({col} = {params.add(v)} OR {col} IS NULL)")
        elif v is None:
            parts.append(f"{col} IS NULL")
        else:
            parts.append(f"{col} = {params.add(v)}")
    return " AND ".join(parts)


def build_dedup_check(entity: Entity, key_values: dict, columns: str = "*") -> tuple[str, ParamBag]:
    """按防重键查已有行（含完整行，用于 duplicates 返回）。"""
    params = ParamBag(entity.db_type)
    where_sql = _dedup_key_clause(entity, key_values, params)
    table = _table(entity)
    return f"SELECT {columns} FROM {table} WHERE {where_sql}", params


def build_first_row(entity: Entity, key_values: dict) -> tuple[str, ParamBag]:
    """按若干列取值取一行完整记录（防重键判重 / 定位已有行用）。

    取代原先手写的 ``SELECT TOP 1 *``：
    - SQL Server：``SELECT TOP 1``；
    - MySQL / SQLite：``LIMIT 1``。
    """
    params = ParamBag(entity.db_type)
    where_sql = _dedup_key_clause(entity, key_values, params)
    table = _table(entity)
    if entity.db_type == dialect.SQLSERVER:
        sql = f"SELECT TOP 1 * FROM {table} WHERE {where_sql}"
    else:
        sql = f"SELECT * FROM {table} WHERE {where_sql} LIMIT 1"
    return sql, params


def build_dedup_candidates(
    entity: Entity,
    non_empty: dict,
    columns: list[str],
    *,
    limit: int,
) -> tuple[str, ParamBag]:
    """取「防重键候选行」，交给 Python 逐列比较（核心在 core/equalsafe.py）。

    为什么不在 SQL 里直接判完：
    防重键里只要有一列是 NULL，``col = ?`` 与 ``col IS NULL`` 的组合在
    不同数据库上行为不一致，而唯一索引对含 NULL 的行根本不生效。
    先把范围缩到候选行，再用空值安全比较在内存里逐列判定，结果才稳定。

    ``non_empty`` 只含非空列（空列没有任何等值条件能命中它）；
    为空时说明防重键全空，此时退化为「该表全表」作为候选范围——
    调用方应同时给出较小的 limit。
    """
    params = ParamBag(entity.db_type)
    table = _table(entity)
    select = ", ".join(_q(entity, c) for c in columns)

    parts: list[str] = []
    for col, value in non_empty.items():
        parts.append(f"{_q(entity, col)} = {params.add(value)}")

    where_sql = (" WHERE " + " AND ".join(parts)) if parts else ""
    if entity.db_type == dialect.SQLSERVER:
        sql = f"SELECT TOP {int(limit)} {select} FROM {table}{where_sql}"
    else:
        sql = f"SELECT {select} FROM {table}{where_sql} LIMIT {int(limit)}"
    return sql, params
