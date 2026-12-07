"""配置校验（设计方案 4.2）。

两个层次的校验：
1. 静态校验（不需要连库）：可写 ⊆ 可读、排序字段、命中策略、无联合主键禁删；
2. 需连库校验：列是否真实存在、防重键是否有唯一索引。

保存配置时同步执行——"保存即校验，不拖到运行时"。
"""

from __future__ import annotations

from dataclasses import dataclass

from ..core.entity import DEDUP_ACTIONS, Entity


@dataclass
class Issue:
    """一条配置问题。level: error 阻断保存；warning 仅提示。"""

    code: str
    message: str
    level: str = "error"

    def to_dict(self) -> dict:
        return {"code": self.code, "message": self.message, "level": self.level}


def _is_error(issues: list[Issue]) -> bool:
    return any(i.level == "error" for i in issues)


def validate_static(entity: Entity) -> list[Issue]:
    """不访问数据库即可判定的问题。"""
    issues: list[Issue] = []

    if not entity.name.strip():
        issues.append(Issue("BAD_NAME", "实体名不能为空"))
    if not entity.physical_object.strip():
        issues.append(Issue("BAD_PHYSICAL_OBJECT", "物理对象（表名/视图名）不能为空"))
    if entity.dedup_action not in DEDUP_ACTIONS:
        issues.append(
            Issue("BAD_DEDUP_ACTION", f"命中策略「{entity.dedup_action}」无效")
        )

    # 有防重键就必须有命中策略（默认值已填，此校验用于防御）
    if entity.has_dedup_key and not entity.dedup_action:
        issues.append(Issue("BAD_DEDUP_ACTION", "配置了防重键，但未指定命中策略"))

    # 幂等：联合主键各列不得重复
    for label, keys in (("联合主键", entity.identity_key), ("防重键", entity.dedup_key)):
        if len(set(keys)) != len(keys):
            issues.append(Issue("DUPLICATE_COLUMN", f"{label}中列重复"))

    readable = entity.readable_columns
    if readable:
        writable_outside = [c for c in entity.writable_columns if c not in readable]
        if writable_outside:
            issues.append(
                Issue(
                    "WRITABLE_OUTSIDE_READABLE",
                    f"可改写字段超出可读范围：{', '.join(writable_outside)}",
                )
            )
        required_outside = [c for c in entity.required_columns if c not in readable]
        if required_outside:
            issues.append(
                Issue(
                    "REQUIRED_OUTSIDE_READABLE",
                    f"不可为空字段超出可读范围：{', '.join(required_outside)}",
                )
            )
        if entity.default_order:
            order_cols = parse_order_columns(entity.default_order)
            missing = [c for c in order_cols if c not in readable]
            if missing:
                issues.append(
                    Issue(
                        "ORDER_NOT_READABLE",
                        f"排序列不在可读字段内：{', '.join(missing)}",
                    )
                )

    # 不可为空字段必须是可改写字段的子集（用户约定，保存时强制执行）
    # 理由：不可为空列若能更新却不在可改写范围内，前端无法修复已有的空值。
    if entity.required_columns:
        not_writable = [c for c in entity.required_columns if c not in entity.writable_columns]
        if not_writable:
            issues.append(
                Issue(
                    "REQUIRED_NOT_WRITABLE",
                    f"不可为空字段必须是可改写字段的子集，以下列不在可改写字段内："
                    f"{', '.join(not_writable)}",
                )
            )

    # 无联合主键 → 删除强制关闭（不是错误，是纪律：保存时改掉并提示）
    if not entity.has_identity_key and entity.allow_delete:
        issues.append(
            Issue(
                "DELETE_WITHOUT_IDENTITY",
                "无联合主键的实体不允许删除，已强制关闭「允许删」",
                level="warning",
            )
        )

    # 无联合主键 → 不能只有『更新』语义；这里只提示 UI，不阻断
    if not entity.has_identity_key and entity.allow_save:
        issues.append(
            Issue(
                "SAVE_WITHOUT_IDENTITY",
                "无联合主键的实体只允许「新增」原语（更新/新增或更新将被拒绝）",
                level="warning",
            )
        )

    # 联合主键应也在可读字段内，否则前端拿不到定位值
    if entity.has_identity_key and readable:
        id_not_readable = [c for c in entity.identity_key if c not in readable]
        if id_not_readable:
            issues.append(
                Issue(
                    "IDENTITY_NOT_READABLE",
                    f"联合主键不在可读字段内，前端将无法定位行：{', '.join(id_not_readable)}",
                    level="warning",
                )
            )

    return issues


def validate_with_schema(
    entity: Entity,
    columns: list[dict],
    unique_indexes: list[dict],
) -> list[Issue]:
    """需要库里表结构的问题：列存在性 + 防重键唯一索引。

    columns: [{"name": "id", "type": "int", ...}]
    unique_indexes: [{"name": "UX_...", "columns": ["账户","交易时间","金额"]}]
    """
    issues = validate_static(entity)
    names = {c["name"] for c in columns}

    declared: list[tuple[str, list[str]]] = [
        ("联合主键", entity.identity_key),
        ("防重键", entity.dedup_key),
        ("可读字段", entity.readable_columns),
        ("可改写字段", entity.writable_columns),
        ("不可为空字段", entity.required_columns),
    ]
    if entity.version_column:
        declared.append(("版本列", [entity.version_column]))
    if entity.auto_fill:
        declared.append(("自动填字段", list(entity.auto_fill.values())))
    if entity.default_order:
        declared.append(("排序列", parse_order_columns(entity.default_order)))

    for label, cols in declared:
        for col in cols:
            if col not in names:
                issues.append(
                    Issue("COLUMN_NOT_FOUND", f"{label}列「{col}」在库中不存在")
                )

    # 防重键的唯一索引：只提示，不拦截（设计方案 6.8）
    # 库在另一台机器，索引可能正在建；挡死会让配置无法保存。
    # 缺失时代码层面仍按串行锁兜底，页面横幅与保存结果里给出告警即可。
    if entity.has_dedup_key:
        matched = match_unique_index(unique_indexes, entity.dedup_key)
        if matched is None:
            issues.append(
                Issue(
                    "DEDUP_INDEX_MISSING",
                    "防重键未在库中找到对应的唯一索引。配置仍会保存，"
                    "写入将依靠数据中心串行锁兜底；建议在库中建立唯一索引以获得数据库级保护",
                    level="warning",
                )
            )
        elif entity.dedup_index and matched["name"] != entity.dedup_index:
            issues.append(
                Issue(
                    "DEDUP_INDEX_MISMATCH",
                    f"配置的唯一索引名「{entity.dedup_index}」与库中「{matched['name']}」不一致",
                    level="warning",
                )
            )

    return issues


def match_unique_index(
    unique_indexes: list[dict], dedup_key: list[str]
) -> dict | None:
    """在唯一索引清单中找列集合与防重键一致的那个（顺序无关）。"""
    target = set(dedup_key)
    for idx in unique_indexes:
        if set(idx.get("columns") or []) == target:
            return idx
    return None


def parse_order_columns(order: str) -> list[str]:
    """把 `申请日期 DESC, id DESC` 解析成 ['申请日期', 'id']。"""
    cols: list[str] = []
    for part in (order or "").split(","):
        piece = part.strip()
        if not piece:
            continue
        tokens = piece.split()
        if tokens:
            cols.append(tokens[0])
    return cols


def sanitize_for_save(entity: Entity) -> tuple[Entity, list[Issue]]:
    """保存前就地修正会被强制关闭的项，返回修正后的实体与提示。"""
    issues = validate_static(entity)
    if not entity.has_identity_key:
        entity.allow_delete = False
    if entity.has_dedup_key and not entity.dedup_index:
        entity.dedup_index = None
    return entity, issues


def has_errors(issues: list[Issue]) -> bool:
    return _is_error(issues)
