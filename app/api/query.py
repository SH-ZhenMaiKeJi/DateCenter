"""查接口的服务逻辑（设计方案 3.1）。

**业务接口不区分数据库类型**：SQL Server / MySQL / SQLite 都走这一个入口，
差异（转义、分页、占位符）由 db/dialect.py 与 db/connection.py 消化。
"""

from __future__ import annotations

from ..core import executor, sqlbuilder
from ..core.entity import Entity
from ..db import connection as DB
from ..db import dialect
from ..errors import action_not_allowed


def run_query(
    entity: Entity,
    config: dict | None,
    where: list,
    order_by: str | None,
    page: int | None,
    page_size: int | None,
    select: list[str] | None,
    return_total: bool | None,
) -> dict:
    if not entity.allow_query:
        raise action_not_allowed(entity.name, "查")

    paged = page is not None
    if paged:
        size = page_size or 20
        if size > sqlbuilder.MAX_PAGE_SIZE:
            size = sqlbuilder.MAX_PAGE_SIZE
        offset = (page - 1) * size
        page_sql, count_sql, params, count_params = sqlbuilder.build_select(
            entity, where, order_by, select, offset, size
        )
    else:
        page_sql, count_sql, params, count_params = sqlbuilder.build_select(
            entity, where, order_by, select, None, None
        )

    with DB.connection_scope(config) as conn:
        # SQLite 的 NUMERIC/DECIMAL 会被驱动取成 float，这里按列声明类型
        # 转回 Decimal 再输出字符串，与 SQL Server / MySQL 口径一致。
        converter = None
        if entity.db_type == dialect.SQLITE:
            from ..db import sqlite_file

            decimals = sqlite_file.decimal_columns(conn, entity.physical_object)
            if decimals:
                converter = executor.decimal_row_converter(decimals)
        data = executor.execute_query(
            conn, page_sql, params.values, entity.db_type, row_converter=converter
        )
        want_total = return_total if return_total is not None else paged
        total = None
        if want_total:
            total = executor.execute_scalar(
                conn, count_sql, count_params.values, entity.db_type
            )

    return {
        "success": True,
        "data": data,
        "total": total,
        "page": page if paged else None,
        "pageSize": (page_size or 20) if paged else None,
    }
