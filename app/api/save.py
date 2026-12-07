"""存接口：三个工作原语 + 防重键判重（设计方案 3.2 / 6.7）。

判定顺序：
1. 校验动作开关与字段权限：
   - 插入：不限制字段权限（列须已登记），但不可为空字段必须完整有值；
   - 更新：只允许「可改写字段」内的列，且本次传了的不可为空列不能为空；
2. 按工作原语决定插入还是更新；
3. 防重键判重（命中按 dedup_action 处理）；
4. 写入（自动填）。

防重键存在时所有判重写入串行化，按数据库类型选锁：
- SQL Server：sp_getapplock（锁归事务所有，事务结束自动释放）；
- MySQL：行级 ``SELECT ... FOR UPDATE``，锁在命中行上，事务提交/回滚即释放，
  比 GET_LOCK（会话级、连接归还时会留下）更不容易误伤连接池里的其他请求；
- SQLite：文件库是串行化的，写入本身受库级写锁保护；
  显式 ``BEGIN IMMEDIATE`` 把「先查后写」整个窗口纳入同一个写事务。

业务接口对前端仍然是同一个 /api/save，不区分数据库类型。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any

from ..config.settings import SETTINGS
from ..core import equalsafe, executor, sqlbuilder, values
from ..core.entity import Entity
from ..db import connection as DB
from ..db import dialect
from ..errors import (
    AppError,
    action_not_allowed,
    field_not_writable,
    no_identity_key,
)


def _as_rows(payload: Any) -> list[dict]:
    if isinstance(payload, dict):
        return [payload]
    return list(payload)


def _split_fields(entity: Entity, data: dict, *, for_update: bool) -> dict[str, Any]:
    """字段权限校验。

    - 插入（for_update=False）：**不限制**字段权限，任何已登记的列都可写；
      但仍要求列名在该实体的「可读字段」内，避免写入未登记列。
    - 更新（for_update=True）：只允许「可改写字段」内的列，其它列整条拒绝。

    联合主键可出现在对象里，但不参与写入。
    """
    cleaned: dict[str, Any] = {}
    writable = set(entity.writable_columns)
    for key, value in data.items():
        if key in entity.identity_key:
            continue
        if for_update:
            if key not in writable:
                raise field_not_writable(entity.name, key)
        else:
            # 插入不限制权限，但必须是该实体登记过的列
            if not entity.is_readable(key):
                raise field_not_writable(entity.name, key)
        cleaned[key] = value
    return cleaned


def _auto_fill_columns(entity: Entity, is_update: bool) -> set[str]:
    """自动填会覆盖到的列，用于必填校验时视为「已提供」。"""
    cols: set[str] = set()
    mapping = entity.auto_fill or {}
    if not is_update:
        if mapping.get("createTime"):
            cols.add(mapping["createTime"])
        if mapping.get("createUser"):
            cols.add(mapping["createUser"])
    if mapping.get("updateTime"):
        cols.add(mapping["updateTime"])
    if mapping.get("updateUser"):
        cols.add(mapping["updateUser"])
    return cols


def _check_required_on_insert(
    entity: Entity, data: dict, auto_cols: set[str], index: int
) -> None:
    """插入：不可为空字段必须全部有值（用户约定）。"""
    required = entity.required_columns
    if not required:
        return
    missing = values.missing_required(data, required, auto_cols)
    if missing:
        raise AppError(
            400,
            "REQUIRED_FIELD_MISSING",
            f"第 {index} 条缺少不可为空字段：{', '.join(missing)}",
            {"index": index, "missing": missing, "source": "配置"},
        )


def _check_required_on_update(entity: Entity, data: dict, index: int) -> None:
    """更新：只检查本次传了的不可为空列，值为空则拒绝。"""
    required = entity.required_columns
    if not required:
        return
    empty = values.empty_in_update(data, required)
    if empty:
        raise AppError(
            400,
            "REQUIRED_FIELD_EMPTY",
            f"第 {index} 条不可为空字段被置为空：{', '.join(empty)}",
            {"index": index, "empty": empty},
        )


def _dedup_lock_name(entity: Entity, key_values: dict) -> str:
    raw = json.dumps(key_values, ensure_ascii=False, sort_keys=True, default=str)
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:24]
    return f"dc:dedup:{entity.name}:{digest}"


def _acquire_lock(conn, entity: Entity, key_values: dict) -> None:
    """按「实体+防重键值」加锁，消除「先查后写」的并发窗口。

    三种数据库的锁机制不同，统一在这里分流：
    - SQL Server：sp_getapplock（Transaction 所有者）；
    - MySQL：行级 FOR UPDATE（由 _fetch_one 的 for_update 参数完成）；
    - SQLite：由 connection.backend 在事务开始处 BEGIN IMMEDIATE 兜住。
    """
    if entity.db_type != dialect.SQLSERVER:
        return  # MySQL / SQLite 的锁在 _fetch_one / 连接层处理
    resource = _dedup_lock_name(entity, key_values)
    cursor = conn.cursor()
    cursor.execute(
        "DECLARE @rc int; "
        "EXEC @rc = sp_getapplock @Resource=?, @LockMode='Exclusive', "
        "@LockOwner='Transaction', @LockTimeout=?; "
        "SELECT @rc AS rc",
        (resource, SETTINGS.lock_timeout_ms),
    )
    row = cursor.fetchone()
    rc = row[0] if row else None
    if rc is not None and rc < 0:
        raise AppError(
            503,
            "LOCK_TIMEOUT",
            f"防重键加锁失败（rc={rc}），可能有并发写入正在进行，请稍后重试",
        )


def _apply_auto_fill(
    entity: Entity, data: dict[str, Any], is_update: bool, user: str | None
) -> None:
    if not entity.auto_fill:
        return
    now = datetime.now()
    mapping = entity.auto_fill
    if not is_update and mapping.get("createTime"):
        data[mapping["createTime"]] = now
    if not is_update and mapping.get("createUser") and user:
        data[mapping["createUser"]] = user
    if mapping.get("updateTime"):
        data[mapping["updateTime"]] = now
    if mapping.get("updateUser") and user:
        data[mapping["updateUser"]] = user


def _fetch_one(
    conn,
    entity: Entity,
    values: dict,
    readable_only: bool = False,
    for_update: bool = False,
) -> dict | None:
    """按给定列取值查一行完整记录。

    for_update=True 时，MySQL 走行级 ``FOR UPDATE``，把「判重 → 写入」之间的
    并发窗口锁住；SQL Server 由 sp_getapplock 负责，SQLite 由写事务负责，
    两者都无需额外的行锁语法。

    注意：本函数不自己开事务，调用方在写路径上已经处于事务中，
    InnoDB 的行锁才会真正生效到提交为止。
    """
    if not values:
        return None
    sql, params = sqlbuilder.build_first_row(entity, values)
    if for_update and entity.db_type == dialect.MYSQL:
        sql += " FOR UPDATE"
    try:
        cursor = conn.cursor()
        cursor.execute(DB.sql_text(sql, entity.db_type), params.values)
        names = [d[0] for d in cursor.description or []]
        row = cursor.fetchone()
    except Exception as exc:  # noqa: BLE001
        raise AppError(
            500,
            "DB_ERROR",
            f"查询已有记录失败：{dialect.classify_error(exc, entity.db_type)}",
        ) from exc
    if row is None:
        return None
    full = dict(_row_to_dict_entity(entity, conn, names, row))
    if readable_only and entity.readable_columns:
        full = {k: v for k, v in full.items() if k in entity.readable_columns}
    return full


def _row_to_dict_entity(entity: Entity, conn, names: list[str], row: Any) -> dict:
    """按实体所属数据库类型转换一行（SQLite 定点数按字符串输出）。"""
    converter = None
    if entity.db_type == dialect.SQLITE:
        from ..db import sqlite_file

        try:
            decimals = sqlite_file.decimal_columns(conn, entity.physical_object)
        except Exception:  # noqa: BLE001
            decimals = set()
        if decimals:
            converter = executor.decimal_row_converter(decimals)
    if converter is not None:
        return converter(names, row)
    return {name: executor.to_json_value(row[i]) for i, name in enumerate(names)}


def _dedup_values(entity: Entity, data: dict) -> dict | None:
    """取防重键各列的值用于判重。

    某些防重列在业务上可以合法为空（如银行流水的「对方账号」：手续费、
    批量结息没有对方账号）。空值的处理交给 ``_find_duplicate`` 的
    空值安全比较，这里原样保留 NULL / "" / 缺失 三种形态。

    只有防重列里出现了 SQL 无法用等号匹配的特殊形态（NaN）才放弃判重。
    """
    if not entity.has_dedup_key:
        return None
    values: dict[str, Any] = {}
    for col in entity.dedup_key:
        value = data.get(col)
        if isinstance(value, float) and value != value:  # NaN 无法用 = 匹配
            return None
        values[col] = value
    return values


# 候选行上限：防重键全为空时退化成全表扫描，这里兜住内存与耗时
_DEDUP_CANDIDATE_LIMIT = 500


def _find_duplicate(conn, entity: Entity, dedup_values: dict) -> dict | None:
    """按防重键找库里已存在的同一行——空值安全的逐列比较。

    不再依赖 ``col = ? OR col IS NULL`` 这种 SQL 拼法：
    - 先用防重键里的**非空列**圈出候选行（能走索引）；
    - 再用 :mod:`core.equalsafe` 逐列比较，``NULL``、``""``、缺失视为相等；
    - 全部列都相同才算重复。

    这样「对方账号为空」这类行才能真正被判重拦住——数据库唯一索引对
    含 NULL 的行不生效，只能在这里兜住。
    """
    columns = list(entity.dedup_key)
    if not columns:
        return None

    non_empty = equalsafe.best_candidate(columns, dedup_values)
    comparator = equalsafe.Equal(columns)

    sql, params = sqlbuilder.build_dedup_candidates(
        entity, non_empty, columns, limit=_DEDUP_CANDIDATE_LIMIT
    )
    try:
        cursor = conn.cursor()
        cursor.execute(DB.sql_text(sql, entity.db_type), params.values)
        names = [d[0] for d in cursor.description or []]
        rows = [dict(zip(names, row)) for row in cursor.fetchall()]
    except Exception as exc:  # noqa: BLE001
        raise AppError(
            500,
            "DB_ERROR",
            f"查询已有记录失败：{dialect.classify_error(exc, entity.db_type)}",
        ) from exc

    hit = comparator.match(dedup_values, rows)
    if hit is None:
        return None

    # 命中后取该行完整内容（含 id 与可读字段），供 duplicates 返回与更新定位
    key_values = {c: hit.get(c) for c in columns}
    return _fetch_one(conn, entity, key_values)


def _identity_of(entity: Entity, data: dict, existing: dict | None = None) -> dict:
    """取一条记录的主键值（用于返回值回填）。

    优先用数据里已有的主键；没有则从库中已有行取。
    """
    if not entity.has_identity_key:
        return {}
    values: dict[str, Any] = {}
    for col in entity.identity_key:
        if col in data and data[col] is not None:
            values[col] = data[col]
        elif existing and existing.get(col) is not None:
            values[col] = existing[col]
    return values


def _merge_identity(entity: Entity, row: dict, ident: dict) -> dict:
    """把主键合并进返回记录：无论原数据是否带主键，返回都必须带。"""
    merged = dict(row)
    for col, value in ident.items():
        merged[col] = value
    return merged


def save(
    entity: Entity,
    config: dict | None,
    payload: Any,
    primitive: str = "新增",
    user: str | None = None,
) -> dict:
    """存接口：返回 savedata（成功）与 errdata（失败）两组数据。

    两阶段处理：
    1. 静态预检 —— 字段权限、必填、主键完整性，不访问数据库；
    2. 连库写入 —— 仅对预检通过的记录执行。单条失败不中断其余。

    savedata 中每条记录：若实体定义了联合主键，必定带主键值。
    errdata 中每条记录：原始数据 + 主键（若能确定）+ 失败原因。
    """
    if not entity.allow_save:
        raise action_not_allowed(entity.name, "存")

    items = _as_rows(payload)
    if not items:
        raise AppError(400, "EMPTY_DATA", "data 为空")
    if len(items) > SETTINGS.batch_limit:
        raise AppError(
            400,
            "BATCH_TOO_LARGE",
            f"批量上限为 {SETTINGS.batch_limit} 条，本次 {len(items)} 条",
        )

    # 无联合主键：不允许「更新」语义（设计方案 3.2）
    effective = primitive
    if not entity.has_identity_key:
        if primitive == "更新":
            raise no_identity_key(entity.name)
        effective = "新增"

    savedata: list[dict] = []
    errdata: list[dict] = []
    inserted = 0
    updated = 0
    skipped = 0
    duplicates: list[dict] = []

    def fail(
        index: int,
        code: str,
        message: str,
        raw: Any,
        ident: dict | None = None,
        details: dict | None = None,
    ) -> None:
        """记录一条失败：原数据 + 主键（若能确定）+ 失败原因 + 结构化细节。

        details 会平铺到该条记录上（如 missing / empty 列清单），
        便于前端精确定位问题，而不是只拿到一句 message。
        """
        item: dict[str, Any] = {
            "index": index,
            "data": raw if isinstance(raw, dict) else {"_raw": raw},
            "code": code,
            "message": message,
        }
        if details:
            for k, v in details.items():
                if k not in ("index", "data", "code", "message"):
                    item[k] = v
        if ident:
            item.update(ident)
        errdata.append(item)

    # ---------------- 第一阶段：静态预检（不连库） ----------------
    candidates: list[tuple[int, dict, dict]] = []
    for index, raw in enumerate(items):
        if not isinstance(raw, dict):
            fail(index, "BAD_ITEM", f"第 {index} 条不是对象", raw)
            continue
        try:
            cleaned = _split_fields(entity, raw, for_update=(effective == "更新"))
            if effective == "更新" and entity.identity_key_values(raw) is None:
                fail(
                    index,
                    "IDENTITY_KEY_MISSING",
                    f"缺少联合主键 {entity.identity_key}：更新必须能定位到行",
                    raw,
                )
                continue
            if effective == "更新":
                _check_required_on_update(entity, cleaned, index)
            else:
                auto_cols = _auto_fill_columns(entity, is_update=False)
                _check_required_on_insert(entity, cleaned, auto_cols, index)
        except AppError as exc:
            fail(index, exc.code, exc.message, raw, _identity_of(entity, raw), exc.details)
            continue
        candidates.append((index, raw, cleaned))

    # ---------------- 第二阶段：连库写入 ----------------
    if candidates:
        with DB.connection_scope(config) as conn:
            for index, raw, cleaned in candidates:
                try:
                    key_values = entity.identity_key_values(raw)
                    data = dict(cleaned)

                    # --- 防重键判重（串行化）---
                    dedup_values = _dedup_values(entity, raw)
                    dedup_hit = None
                    if dedup_values is not None:
                        _acquire_lock(conn, entity, dedup_values)
                        # 空值安全的逐列比较：NULL / "" / 缺失 一视同仁，
                        # 不依赖数据库对 NULL 的等值语义（见 core/equalsafe.py）
                        dedup_hit = _find_duplicate(conn, entity, dedup_values)

                    if dedup_hit is not None:
                        handled = _handle_duplicate(
                            conn, entity, index, dedup_values, dedup_hit, data, user
                        )
                        if handled is not None:
                            outcome, key_out = handled
                            conn.commit()
                            if outcome == "updated":
                                ident = _merge_identity(
                                    entity, key_out or {},
                                    _identity_of(entity, raw, dedup_hit),
                                )
                                updated += 1
                                savedata.append(
                                    _merge_identity(
                                        entity, _row_payload(entity, data, raw), ident
                                    )
                                )
                            else:
                                skipped += 1
                                if outcome == "collected":
                                    duplicates.append(
                                        {
                                            "index": index,
                                            "key": dedup_values,
                                            "existing": dedup_hit,
                                        }
                                    )
                                    errdata.append(
                                        {
                                            "index": index,
                                            "data": _merge_identity(
                                                entity,
                                                _row_payload(entity, data, raw),
                                                dedup_values,
                                            ),
                                            "code": "DUPLICATE",
                                            "message": "防重键命中已有记录，已跳过",
                                            "existing": dedup_hit,
                                        }
                                    )
                            continue

                    # --- 按工作原语写入 ---
                    existing = None
                    if effective in ("更新", "新增或更新") and key_values is not None:
                        existing = _fetch_one(conn, entity, key_values)

                    if effective == "更新":
                        if existing is None:
                            fail(
                                index,
                                "NOT_FOUND",
                                "按联合主键定位不到记录，更新被拒绝（不会静默新增）",
                                raw,
                                key_values,
                            )
                            continue
                        _apply_auto_fill(entity, data, True, user)
                        if data:
                            sql, params = sqlbuilder.build_update(
                                entity, data, _row_where(entity, key_values)
                            )
                            executor.execute_write(conn, sql, params.values, entity.db_type)
                        conn.commit()
                        updated += 1
                        ident = _merge_identity(
                            entity, key_values or {},
                            _identity_of(entity, raw, existing),
                        )
                        savedata.append(
                            _merge_identity(entity, _row_payload(entity, data, raw), ident)
                        )
                        continue

                    if effective == "新增或更新" and existing is not None:
                        _check_required_on_update(entity, data, index)
                        _apply_auto_fill(entity, data, True, user)
                        if data:
                            sql, params = sqlbuilder.build_update(
                                entity, data, _row_where(entity, key_values)
                            )
                            executor.execute_write(conn, sql, params.values, entity.db_type)
                        conn.commit()
                        updated += 1
                        ident = _merge_identity(
                            entity, key_values or {},
                            _identity_of(entity, raw, existing),
                        )
                        savedata.append(
                            _merge_identity(entity, _row_payload(entity, data, raw), ident)
                        )
                        continue

                    # --- 新增 ---
                    _apply_auto_fill(entity, data, False, user)
                    if not data:
                        fail(index, "EMPTY_DATA", "没有可写入的字段", raw)
                        continue
                    sql, params = sqlbuilder.build_insert(entity, data)
                    cursor = conn.cursor()
                    cursor.execute(DB.sql_text(sql, entity.db_type), params.values)
                    row = None
                    if entity.has_identity_key and entity.db_type == dialect.SQLSERVER:
                        # SQL Server 的 OUTPUT INSERTED.* 只有它自己有
                        row = cursor.fetchone()
                    backfilled = None
                    if row is None and entity.has_identity_key:
                        backfilled = executor.last_inserted_identity(conn, entity, data)
                    conn.commit()

                    inserted += 1
                    if row is not None:
                        ident = {
                            col: executor.to_json_value(row[i])
                            for i, col in enumerate(entity.identity_key)
                        }
                    elif backfilled:
                        ident = {
                            col: executor.to_json_value(v) for col, v in backfilled.items()
                        }
                    else:
                        ident = key_values or {}
                    savedata.append(
                        _merge_identity(entity, _row_payload(entity, data, raw), ident)
                    )

                except AppError as exc:
                    try:
                        conn.rollback()
                    except Exception:  # noqa: BLE001
                        pass
                    ident = None
                    try:
                        ident = _identity_of(entity, raw)
                    except Exception:  # noqa: BLE001
                        ident = None
                    fail(index, exc.code, exc.message, raw, ident, exc.details)
                except Exception as exc:  # noqa: BLE001
                    try:
                        conn.rollback()
                    except Exception:  # noqa: BLE001
                        pass
                    fail(
                        index,
                        "DB_ERROR",
                        f"写入失败：{dialect.classify_error(exc, entity.db_type)}",
                        raw,
                    )

    result: dict[str, Any] = {
        "success": not errdata,
        "savedata": savedata,
        "errdata": errdata,
        "inserted": inserted,
        "updated": updated,
        "skipped": skipped,
        "total": len(items),
        "saved": len(savedata),
        "failed": len(errdata),
    }
    if duplicates:
        result["duplicates"] = duplicates
    return result


def _row_payload(entity: Entity, data: dict, raw: dict) -> dict:
    """返回给前端的行内容：写入的字段 + 原始提交的字段（便于前端替换原对象）。"""
    merged = dict(raw)
    merged.update(data)
    return merged


def _row_where(entity: Entity, key_values: dict) -> list[dict]:
    return [{"field": k, "op": "=", "value": v} for k, v in key_values.items()]


def _handle_duplicate(
    conn,
    entity: Entity,
    index: int,
    dedup_values: dict,
    existing: dict,
    data: dict,
    user: str | None,
) -> tuple[str, dict | None] | None:
    """按 dedup_action 处理防重命中。

    返回 (outcome, key) 表示已处理；返回 None 表示交给后续写入逻辑。
    outcome: "collected" / "skipped" / "updated"
    """
    action = entity.dedup_action

    if action == "拒绝":
        raise AppError(
            409,
            "DUPLICATE_KEY",
            f"第 {index} 条防重键命中已有记录，写入被拒绝",
            {"index": index, "key": dedup_values, "existing": existing},
        )
    if action == "收集返回":
        return ("collected", None)
    if action == "跳过":
        return ("skipped", None)

    # 更新：以本次提供的字段覆盖已有行
    key_values = {
        c: existing.get(c) for c in entity.identity_key if c in existing
    }
    # 命中"更新"同样属于修改已有行，需按更新规则检查不可为空（只查本次传了的列）
    _check_required_on_update(entity, data, index)
    _apply_auto_fill(entity, data, True, user)
    if data and key_values:
        sql, params = sqlbuilder.build_update(
            entity, data, _row_where(entity, key_values)
        )
        executor.execute_write(conn, sql, params.values, entity.db_type)
    return ("updated", key_values or None)
