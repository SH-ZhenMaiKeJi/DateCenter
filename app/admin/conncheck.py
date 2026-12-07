"""切换数据库连接时的结构比对（纯函数，不碰数据库）。

背景：配置页上换一次连接，旧实现会用新连接重新渲染字段勾选区，
一旦新库里没有这张表、或者列对不上，用户已配好的联合主键 / 防重键 /
可读可写字段就会被「按新列清单重绘」直接抹掉。默认清除用户的配置是错的。

这里的判定口径（与产品确认过）：

- **配置列与表一致，但表的列可以多**：已用到的每一列都必须在目标对象里存在；
  目标对象多出来的列不算问题（只提示）。
- **顺序不影响**：按列名集合比对。
- **类型不一致不锁定**，只给提示。
- 已用列 = 联合主键 ∪ 防重键 ∪ 可读 ∪ 可改写 ∪ 不可为空 ∪ 版本列 ∪ 自动填的值。
  可读字段为空表示「全部可读」，它不是一份列清单，不参与并集。
"""

from __future__ import annotations

from ..core.validator import Issue, match_unique_index, parse_order_columns

# 各种列清单在提示语里的称呼
_DECLARED_LISTS = (
    ("identity_key", "联合主键"),
    ("dedup_key", "防重键"),
    ("readable_columns", "可读字段"),
    ("writable_columns", "可改写字段"),
    ("required_columns", "不可为空字段"),
)

# 判定不通过时统一使用的错误码（前端据此锁定保存按钮）
CONNECTION_MISMATCH = "CONNECTION_MISMATCH"
# 连接本身不可用（不存在 / 停用 / 连不上）：同样锁定，但错误码区分开
CONNECTION_UNAVAILABLE = "CONNECTION_UNAVAILABLE"


def _norm(name: str) -> str:
    """列名归一化：去空白后比较。

    SQL Server 的大小写敏感性取决于库的排序规则（collation），这里不擅自
    忽略大小写——否则真把 `Name` 和 `name` 判成同一列，会把配置指到错的列。
    只做去掉首尾空格的归一化，避免脏数据造成误判。
    """
    return str(name or "").strip()


def declared_columns(entity) -> dict[str, list[str]]:
    """该实体已用到的列，按来源分组（值为该来源引用到的列）。"""
    out: dict[str, list[str]] = {}
    for attr, label in _DECLARED_LISTS:
        cols = [_norm(c) for c in (getattr(entity, attr, None) or []) if _norm(c)]
        if cols:
            out[label] = cols
    if getattr(entity, "version_column", None):
        out["版本列"] = [_norm(entity.version_column)]
    auto_fill = getattr(entity, "auto_fill", None) or {}
    if auto_fill:
        cols = [_norm(v) for v in auto_fill.values() if _norm(v)]
        if cols:
            out["自动填字段"] = cols
    if getattr(entity, "default_order", None):
        cols = [_norm(c) for c in parse_order_columns(entity.default_order) if _norm(c)]
        if cols:
            out["排序列"] = cols
    return out


def used_columns(entity) -> list[str]:
    """已用列的去重并集（保持首次出现的顺序）。"""
    seen: dict[str, None] = {}
    for cols in declared_columns(entity).values():
        for col in cols:
            seen.setdefault(col, None)
    return list(seen)


def compare_columns(
    entity,
    columns: list[dict],
    what: str = "对象",
    expected_types: dict[str, str] | None = None,
    unique_indexes: list[dict] | None = None,
    baseline_columns: list[str] | None = None,
) -> dict:
    """比对「配置已用列」与「目标对象的真实列」。

    columns: [{"name": ..., "type_name": ...}]；SQL 视图解析出的列只需 name
    what: 提示语里对目标对象的称呼，如「表『付款申请』」
    expected_types: 配置时各列的类型（列名 → 类型名），给了才做类型提示
    unique_indexes: 目标对象的唯一索引；给了才做防重键索引提示
    baseline_columns: 原连接上该对象当时的完整列清单。可读字段为空表示
        「全部列可读」，此时它才是真正的配置范围；给了就一并参与比对。

    返回 dict：
      ok            是否通过（无 error 级问题）；False 时前端锁定保存
      missing       目标里缺失的配置列
      extra         目标多出来的列（只提示，不阻断）
      type_mismatch [{"column", "configured", "actual"}]（只提示）
      used/actual   两侧实际参与比对的列清单（供页面展示）
      issues        可直接展示 / 拼进保存结果的 Issue 字典列表
    """
    actual_raw = {
        str(c.get("name")): c for c in columns if c.get("name") and _norm(c.get("name"))
    }
    actual_names = set(actual_raw)
    actual_norm = set(_norm(n) for n in actual_names)
    # 类型也按归一化名索引，避免配置里的列名带空格时查不到
    actual_types = {_norm(n): c.get("type_name") for n, c in actual_raw.items()}

    used = used_columns(entity)
    # 可读字段为空 = 全部可读：原连接上的完整列清单就是配置范围，
    # 否则目标表少掉未显式勾选的列时会被判成「一致」，等到保存才报错。
    if not (getattr(entity, "readable_columns", None) or []) and baseline_columns:
        seen = set(used)
        for col in baseline_columns:
            col = _norm(col)
            if col and col not in seen:
                seen.add(col)
                used.append(col)

    used_set = set(used)
    missing = [c for c in used if c not in actual_norm]
    extra = sorted(n for n in actual_norm if n not in used_set)

    issues: list[Issue] = []
    if missing:
        issues.append(
            Issue(
                CONNECTION_MISMATCH,
                f"{what}中缺少配置已用到的列：{', '.join(missing)}",
            )
        )

    type_mismatch: list[dict] = []
    for col, want in (expected_types or {}).items():
        key = _norm(col)
        have = actual_types.get(key)
        if not key or key not in actual_norm:
            continue
        if want and have and str(want).strip().lower() != str(have).strip().lower():
            type_mismatch.append(
                {"column": col, "configured": str(want), "actual": str(have)}
            )
    if type_mismatch:
        issues.append(
            Issue(
                "COLUMN_TYPE_CHANGED",
                "以下列的类型与配置时不同（不影响保存，请确认业务含义仍一致）："
                + "；".join(
                    f"{m['column']}（{m['configured']} → {m['actual']}）"
                    for m in type_mismatch
                ),
                level="warning",
            )
        )

    # 防重键在目标里没有对应唯一索引：沿用保存时的口径，只提示不拦截
    dedup_key = list(getattr(entity, "dedup_key", None) or [])
    if dedup_key and unique_indexes is not None:
        if match_unique_index(unique_indexes, dedup_key) is None:
            issues.append(
                Issue(
                    "DEDUP_INDEX_MISSING",
                    "目标库中防重键未找到对应的唯一索引，写入将依靠串行锁兜底",
                    level="warning",
                )
            )

    return {
        "ok": not any(i.level == "error" for i in issues),
        "missing": missing,
        "extra": extra,
        "type_mismatch": type_mismatch,
        "used": used,
        "actual": sorted(actual_names),
        "issues": [i.to_dict() for i in issues],
    }


def failure(message: str, code: str = CONNECTION_MISMATCH) -> dict:
    """构造一个「直接判负」的结果（连不上库 / 表不存在 / SQL 跑不通）。"""
    return {
        "ok": False,
        "missing": [],
        "extra": [],
        "type_mismatch": [],
        "used": [],
        "actual": [],
        "issues": [Issue(code, message).to_dict()],
    }
