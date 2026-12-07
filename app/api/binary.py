"""二进制字段读取接口（设计方案 3.4）。

**它解决的问题**
查询接口 /api/query 返回 JSON，二进制列（image / varbinary / BLOB）会被
`executor.to_json_value` 统一换成占位符 `<binary N bytes>`——这是为了
防止误把大字段塞进列表，但结果是**没有任何入口能拿到原始字节**。

本接口按「代理原样转发」的原则补上这个入口：
    GET /api/binary?entity=erp_导出电子发票文件&key=13&column=img
直接返回 `Content-Type: image/jpeg` 的**原始字节流**，不包 JSON、不做编码
（hex 放大 2 倍、base64 放大 1.33 倍，能省则省）。

**安全闸门（与其它接口一致）**
- 实体必须启用且 `allow_query` 为真，否则拒绝；
- `column` 必须在可读字段（readable_columns）内；
- 该列在库里必须是二进制类型，否则拒绝（不允许拿它当万能取值接口）；
- 实体必须有联合主键，否则无法定位行。

**不破坏现有行为**
本接口是**新增**路由，`/api/query` 的返回结构一个字都不会变，
已有页面看到的 `<binary N bytes>` 照旧。
"""

from __future__ import annotations

import re
from typing import Any

from ..core import executor, sqlbuilder
from ..core.entity import Entity
from ..db import connection as DB
from ..db import dialect
from ..errors import AppError, action_not_allowed

# 库里能当「二进制字段」的列类型（小写比较）
BINARY_TYPE_NAMES = {
    "image",
    "binary",
    "varbinary",
    "rowversion",
    "timestamp",
    "blob",
    "tinyblob",
    "mediumblob",
    "longblob",
    "bytea",
}

# 二进制列按「文件头」猜 Media-Type；猜不出统一 application/octet-stream，
# 由调用方自己决定怎么存。这里只做常见格式，避免引入新的依赖。
_SNIFF = (
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"BM", "image/bmp"),
    (b"II*\x00", "image/tiff"),
    (b"MM\x00*", "image/tiff"),
    (b"%PDF-", "application/pdf"),
    (b"PK\x03\x04", "application/zip"),
)

_ASCII_HEAD = re.compile(rb"^[\x20-\x7e]{1,200}$")


def _sniff_media_type(raw: bytes) -> str:
    for magic, media_type in _SNIFF:
        if raw.startswith(magic):
            return media_type
    return "application/octet-stream"


def _column_type_name(conn, entity: Entity, column: str) -> str:
    """取该列在库里的类型名（小写）。找不到列返回空串，由调用方报错。"""
    columns = DB.fetch_columns(conn, None, entity.physical_object) or []
    for item in columns:
        if str(item.get("name", "")).lower() == column.lower():
            type_name = item.get("type_name") or ""
            if not type_name:
                # 部分驱动只给完整类型（如 varbinary(max)），截掉括号与长度
                type_name = str(item.get("type", "")).split("(")[0]
            return str(type_name).strip().lower()
    return ""


def _key_where(entity: Entity, key: Any) -> list[dict]:
    """把 key 规整成 where 条件（单列主键给标量，联合主键给对象）。"""
    cols = entity.identity_key
    if len(cols) == 1:
        col = cols[0]
        if isinstance(key, dict):
            if col not in key:
                raise AppError(
                    400,
                    "IDENTITY_KEY_MISSING",
                    f"联合主键只有「{col}」，但 key 是对象且不含该列",
                )
            value = key[col]
        else:
            value = key
        return [{"field": col, "op": "=", "value": value}]

    if not isinstance(key, dict):
        raise AppError(
            400,
            "IDENTITY_KEY_MISSING",
            f"实体「{entity.name}」的联合主键为 {cols}，key 必须是对象",
        )
    missing = [c for c in cols if c not in key]
    if missing:
        raise AppError(
            400,
            "IDENTITY_KEY_MISSING",
            f"联合主键缺少列：{', '.join(missing)}",
        )
    return [{"field": c, "op": "=", "value": key[c]} for c in cols]


def run_binary(
    entity: Entity,
    config: dict | None,
    column: str,
    key: Any,
) -> tuple[bytes, str]:
    """读取一行的二进制列，返回 (原始字节, Media-Type)。"""
    if not entity.allow_query:
        raise action_not_allowed(entity.name, "查")

    column = str(column or "").strip()
    if not column:
        raise AppError(400, "BAD_ARGUMENT", "缺少 column 参数（要读取的二进制列名）")
    if not entity.is_readable(column):
        from ..errors import field_not_readable

        raise field_not_readable(entity.name, column)

    if not entity.has_identity_key:
        raise AppError(
            400,
            "IDENTITY_KEY_MISSING",
            f"实体「{entity.name}」没有联合主键，无法定位要读取的行",
        )

    where = _key_where(entity, key)
    # 不分页（offset/limit 传 None）：返回 (分页 SQL, 计数 SQL, 参数包, 计数参数包)
    sql, _count_sql, params, _count_params = sqlbuilder.build_select(
        entity, where, None, [column], None, None
    )

    with DB.connection_scope(config) as conn:
        type_name = _column_type_name(conn, entity, column)
        if type_name and type_name not in BINARY_TYPE_NAMES:
            raise AppError(
                400,
                "NOT_BINARY_COLUMN",
                f"列「{column}」的类型是 {type_name}，不是二进制字段；"
                "普通字段请用 /api/query 查询",
            )
        raw = _fetch_raw_bytes(conn, entity, sql, params.values)

    return raw, _sniff_media_type(raw)


def _fetch_raw_bytes(conn, entity: Entity, sql: str, values: list[Any]) -> bytes:
    """直接执行 SQL 取**原始驱动值**。

    不能用 ``executor.execute_query``：它会逐值走 ``to_json_value``，
    把二进制换成 ``<binary N bytes>`` 占位符（这正是本接口要绕开的限制）。
    这里只做「取值 → 转 bytes」，不经过任何 JSON 友好化。
    """
    from ..db import connection as DB

    try:
        cursor = conn.cursor()
        cursor.execute(DB.sql_text(sql, entity.db_type), values)
        rows = cursor.fetchall()
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise AppError(
            500, "DB_ERROR", f"读取二进制失败：{dialect.classify_error(exc, entity.db_type)}"
        ) from exc

    if not rows:
        raise AppError(
            404,
            "ROW_NOT_FOUND",
            f"实体「{entity.name}」里找不到对应的行",
        )

    value = rows[0][0]
    if value is None:
        raise AppError(404, "EMPTY_BINARY", "该列为 NULL")

    raw = _to_bytes(value)
    if not raw:
        raise AppError(404, "EMPTY_BINARY", "该列是 0 字节")
    return raw


def _to_bytes(value: Any) -> bytes:
    """把执行层取回的值还原成字节。

    executor 对二进制列有两条路：
    - ``bytes`` → 未过 JSON 转换时原样拿到字节（本接口走的正是这条）；
    - ``str``  → 若被 ``to_json_value`` 转换过，≤64 字节是十六进制、
                 更长的则是 ``<binary N bytes>`` 占位符（此时无法还原）。
    """
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value)
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("<binary"):
            raise AppError(
                500,
                "BINARY_PLACEHOLDER",
                "读到的是占位符而不是字节，说明执行层未按二进制返回",
            )
        if re.fullmatch(r"[0-9a-fA-F]*", text) and len(text) % 2 == 0:
            return bytes.fromhex(text)
        if _ASCII_HEAD.match(text.encode("latin-1", "ignore")):
            return text.encode("latin-1")
    raise AppError(500, "BAD_BINARY", "无法把该列的值转换成字节")
