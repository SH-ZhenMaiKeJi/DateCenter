"""表结构探测：列清单、唯一索引、样例行、行数（设计方案 9.4）。

三种数据库走同一组入口，具体读法由 db/connection.py 分发。

文件数据库（SQLite）的探测额外用**只读连接**（mode=ro + query_only）：
查看数据绝不应该改动用户的文件。
"""

from __future__ import annotations

from ..core.validator import Issue
from ..db import connection as DB
from ..db import dialect
from ..db import sqlite_file
from ..errors import AppError


def _scope(config: dict | None, readonly: bool):
    """按是否需要只读连接选实现。SQL Server / MySQL 没有这个区分。"""
    if readonly and dialect.db_type_of(config) == dialect.SQLITE:
        return sqlite_file.connect_readonly((config or {}).get("db_file_path") or "")
    return DB.connection_scope(config)


def inspect_object(config: dict | None, physical_object: str, top: int = 20) -> dict:
    """预览物理对象。返回列、唯一索引、样例行、行数估计。"""
    if not physical_object or not physical_object.strip():
        raise AppError(400, "BAD_PHYSICAL_OBJECT", "请填写表名或视图名")

    db_type = dialect.db_type_of(config)
    try:
        with _scope(config, readonly=True) as conn:
            columns = DB.fetch_columns(conn, config, physical_object)
            if not columns:
                raise AppError(
                    404,
                    "OBJECT_NOT_FOUND",
                    f"在库中找不到对象「{physical_object}」（或当前账号无权查看）",
                )
            indexes = DB.fetch_unique_indexes(conn, config, physical_object)
            row_count = DB.estimate_row_count(conn, config, physical_object)
            sample = _safe_sample(conn, config, physical_object, columns, top)
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise AppError(
            500, "DB_ERROR", f"预览失败：{dialect.classify_error(exc, db_type)}"
        ) from exc

    return {
        "object": physical_object,
        "db_type": db_type,
        "columns": columns,
        "indexes": indexes,
        "row_count": row_count,
        "sample": sample,
        "sample_columns": [c["name"] for c in columns],
    }


# 二进制/大文本字段不取样：避免把图片、长文本拖进页面
_SAFE_TYPES = {
    "image", "varbinary", "binary", "text", "ntext", "xml", "geography", "geometry",
    "blob", "mediumblob", "longblob", "tinyblob", "longtext", "mediumtext",
}


def _safe_sample(
    conn, config: dict | None, physical_object: str, columns: list[dict], top: int
) -> list[dict]:
    """样例行：跳过二进制大字段，避免把图片拖进页面。"""
    names = [c["name"] for c in columns if str(c.get("type_name") or "") not in _SAFE_TYPES]
    try:
        rows = DB.fetch_sample_rows(conn, config, physical_object, names or None, top)
    except Exception:  # noqa: BLE001 - 取样失败不影响列与索引预览
        return []
    from ..core.executor import to_json_value

    result = [{k: to_json_value(v) for k, v in row.items()} for row in rows]

    # SQLite 的 NUMERIC/DECIMAL 会被驱动取成 float；按列声明类型转成字符串，
    # 与业务接口「金额一律是字符串」的口径保持一致。
    if dialect.db_type_of(config) == dialect.SQLITE:
        try:
            decimals = sqlite_file.decimal_columns(conn, physical_object)
        except Exception:  # noqa: BLE001
            decimals = set()
        if decimals:
            from decimal import Decimal, InvalidOperation

            for row in result:
                for col in list(row):
                    value = row[col]
                    if col in decimals and isinstance(value, (int, float)):
                        try:
                            row[col] = format(Decimal(str(value)), "f")
                        except (InvalidOperation, ValueError):
                            pass
    return result


def probe_entity(entity) -> list[Issue]:
    """重载配置时核对实体：列存在性 + 防重键唯一索引（设计方案 6.8）。

    只对配置了防重键的实体做成本较高的检查；其余实体在保存配置时已校验。
    """
    if not entity.has_dedup_key:
        return []
    from ..core.config_store import STORE
    from ..core.validator import validate_with_schema

    config = STORE.get_connection(entity.connection_name)
    if not config:
        return [
            Issue(
                "CONNECTION_NOT_CONFIGURED",
                f"实体引用的连接「{entity.connection_name}」不存在",
                level="warning",
            )
        ]
    with _scope(config, readonly=True) as conn:
        columns = DB.fetch_columns(conn, config, entity.physical_object)
        indexes = DB.fetch_unique_indexes(conn, config, entity.physical_object)
    return validate_with_schema(entity, columns, indexes)
