"""删接口（设计方案 3.3）。

规则（三种数据库一致）：
- 实体开关 allow_delete 为假 → 拒绝；
- 无联合主键 → 拒绝（没有定位依据）；
- 不存在视为成功（幂等）；
- 不提供批量删。
"""

from __future__ import annotations

from typing import Any

from ..core import executor, sqlbuilder
from ..core.entity import Entity
from ..db import connection as DB
from ..db import dialect
from ..errors import AppError, action_not_allowed


def _key_where(entity: Entity, key: Any) -> list[dict]:
    cols = entity.identity_key
    if len(cols) == 1:
        col = cols[0]
        if isinstance(key, dict):
            if col not in key:
                raise AppError(
                    400,
                    "IDENTITY_KEY_MISSING",
                    f"联合主键只有「{col}」，但提供的是对象且不含该列",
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


def delete(entity: Entity, config: dict | None, key: Any) -> dict:
    if not entity.can_delete:
        if not entity.has_identity_key:
            raise AppError(
                400,
                "ACTION_NOT_ALLOWED",
                f"实体「{entity.name}」没有联合主键，不能执行删除",
            )
        raise action_not_allowed(entity.name, "删")

    where = _key_where(entity, key)
    sql, params = sqlbuilder.build_delete(entity, where)

    with DB.connection_scope(config) as conn:
        try:
            deleted = executor.execute_write(conn, sql, params.values, entity.db_type)
            conn.commit()
        except Exception as exc:  # noqa: BLE001
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            if isinstance(exc, AppError):
                raise
            raise AppError(
                500,
                "DB_ERROR",
                f"删除执行失败：{dialect.classify_error(exc, entity.db_type)}",
            ) from exc

    return {"success": True, "deleted": max(deleted, 0)}
