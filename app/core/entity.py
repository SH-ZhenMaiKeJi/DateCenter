"""实体配置对象（设计方案第四章）。

把 SQLite 里的扁平行转换成有语义的对象：
- JSON 文本字段（联合主键/防重键/字段白名单）在加载时解析成列表；
- 联合主键为空 → 只允许纯新增、删除强制关闭；
- 不可为空字段：插入时必须全部有值，更新时只检查本次传了的列。

字段权限模型（v3.1）：
- 可读字段  → 查询能看到哪些列；
- 可改写字段 → **更新时**能改哪些列；插入不限制字段权限；
- 不可为空字段 → 值不能为空，且必须 ⊆ 可改写字段（保存时强制）。

术语约定：对使用者称「联合主键」，代码与数据库列名沿用 identity_key。
联合主键是**逻辑主键**，不必等于数据库 PK：它只负责「唯一定位一行」，
单列或联合列均可，也可以为空（为空则只允许新增）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

DEDUP_ACTIONS = ("拒绝", "收集返回", "跳过", "更新")


def _json_list(raw: Any) -> list[str]:
    if raw is None or raw == "":
        return []
    if isinstance(raw, list):
        return [str(x) for x in raw]
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if isinstance(value, dict):
        return [str(x) for x in value]
    if isinstance(value, list):
        return [str(x) for x in value]
    return []


def _json_dict(raw: Any) -> dict[str, str]:
    if raw is None or raw == "":
        return {}
    if isinstance(raw, dict):
        return {str(k): str(v) for k, v in raw.items()}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    if isinstance(value, dict):
        return {str(k): str(v) for k, v in value.items()}
    return {}


@dataclass
class Entity:
    name: str
    physical_object: str
    # SQL 视图：一句 SELECT。非空时查询把它当成一张只读临时表，
    # physical_object 仍保留（切换回物理表时用），但不再生效。
    sql_text: str | None = None
    module: str = ""          # 项目内的业务区块，仅作分类标签，可为空
    project: str = "未分类"
    connection_name: str = "default"
    # 连接所属数据库类型（sqlserver / mysql / sqlite）。由配置仓库在加载时
    # 按连接配置回填，决定 SQL 方言；不是数据库里的一列。
    db_type: str = "sqlserver"
    identity_key: list[str] = field(default_factory=list)
    dedup_key: list[str] = field(default_factory=list)
    dedup_index: str | None = None
    dedup_action: str = "拒绝"
    allow_query: bool = True
    allow_save: bool = False
    allow_delete: bool = False
    readable_columns: list[str] = field(default_factory=list)  # 空 = 全部
    writable_columns: list[str] = field(default_factory=list)  # 空 = 更新时不可写
    required_columns: list[str] = field(default_factory=list)  # 不可为空字段
    default_order: str | None = None
    auto_fill: dict[str, str] = field(default_factory=dict)
    version_column: str | None = None
    enabled: bool = True
    description: str | None = None

    # ---------------- 语义判定 ----------------

    @property
    def is_sql_view(self) -> bool:
        """是否是 SQL 视图（用户录入 SELECT 的只读临时表）。"""
        return bool((self.sql_text or "").strip())

    @property
    def has_identity_key(self) -> bool:
        return bool(self.identity_key)

    @property
    def has_dedup_key(self) -> bool:
        return bool(self.dedup_key)

    @property
    def can_delete(self) -> bool:
        """无联合主键 → 永远不能删（设计方案 3.3 / 4.2）；SQL 视图一律只读。"""
        return self.allow_delete and self.has_identity_key and not self.is_sql_view

    @property
    def effective_readable(self) -> list[str] | None:
        """None 表示全部列。"""
        return self.readable_columns or None

    def is_readable(self, column: str, all_columns: list[str] | None = None) -> bool:
        if not self.readable_columns:
            return True
        return column in self.readable_columns

    def is_writable(self, column: str) -> bool:
        return column in self.writable_columns

    def is_required(self, column: str) -> bool:
        return column in self.required_columns

    def identity_key_values(self, data: dict[str, Any]) -> dict[str, Any] | None:
        """从数据里取联合主键；任一列缺失则返回 None。"""
        if not self.identity_key:
            return None
        values: dict[str, Any] = {}
        for col in self.identity_key:
            if col not in data or data[col] is None:
                return None
            values[col] = data[col]
        return values

    # ---------------- 序列化 ----------------

    @classmethod
    def from_row(cls, row: dict) -> "Entity":
        allow_delete = bool(row.get("allow_delete"))
        identity_key = _json_list(row.get("identity_key"))
        # 无联合主键：删除强制关闭（配置校验阶段已提示，这里再兜一次）
        if not identity_key:
            allow_delete = False
        return cls(
            name=row["name"],
            module=row.get("module") or "",
            project=row.get("project") or "未分类",
            physical_object=row["physical_object"],
            sql_text=(row.get("sql_text") or "").strip() or None,
            connection_name=row.get("connection_name") or "default",
            identity_key=identity_key,
            dedup_key=_json_list(row.get("dedup_key")),
            dedup_index=row.get("dedup_index") or None,
            dedup_action=row.get("dedup_action") or "拒绝",
            allow_query=bool(row.get("allow_query", 1)),
            allow_save=bool(row.get("allow_save", 0)),
            allow_delete=allow_delete,
            readable_columns=_json_list(row.get("readable_columns")),
            writable_columns=_json_list(row.get("writable_columns")),
            required_columns=_json_list(row.get("required_columns")),
            default_order=row.get("default_order") or None,
            auto_fill=_json_dict(row.get("auto_fill")),
            version_column=row.get("version_column") or None,
            enabled=bool(row.get("enabled", 1)),
            description=row.get("description"),
        )

    def to_row(self) -> dict:
        """转换为可直接 upsert 的 SQLite 行（JSON 序列化为文本）。"""
        return {
            "name": self.name,
            "module": self.module,
            "project": self.project or "未分类",
            "connection_name": self.connection_name,
            "physical_object": self.physical_object,
            "sql_text": self.sql_text or None,
            "identity_key": json.dumps(self.identity_key, ensure_ascii=False),
            "dedup_key": json.dumps(self.dedup_key, ensure_ascii=False),
            "dedup_index": self.dedup_index,
            "dedup_action": self.dedup_action,
            "allow_query": 1 if self.allow_query else 0,
            "allow_save": 1 if self.allow_save else 0,
            "allow_delete": 1 if self.allow_delete else 0,
            "readable_columns": (
                json.dumps(self.readable_columns, ensure_ascii=False)
                if self.readable_columns
                else None
            ),
            "writable_columns": (
                json.dumps(self.writable_columns, ensure_ascii=False)
                if self.writable_columns
                else None
            ),
            "required_columns": json.dumps(self.required_columns, ensure_ascii=False),
            "default_order": self.default_order,
            "auto_fill": json.dumps(self.auto_fill, ensure_ascii=False) if self.auto_fill else None,
            "version_column": self.version_column,
            "enabled": 1 if self.enabled else 0,
            "description": self.description,
        }

    def summary(self) -> dict:
        """给管理页面用的展示结构。"""
        return {
            "name": self.name,
            "module": self.module,
            "project": self.project,
            "physical_object": self.physical_object,
            "sql_text": self.sql_text,
            "is_sql_view": self.is_sql_view,
            "connection_name": self.connection_name,
            "identity_key": self.identity_key,
            "dedup_key": self.dedup_key,
            "dedup_index": self.dedup_index,
            "dedup_action": self.dedup_action,
            "allow_query": self.allow_query,
            "allow_save": self.allow_save,
            "allow_delete": self.allow_delete,
            "readable_columns": self.readable_columns,
            "writable_columns": self.writable_columns,
            "required_columns": self.required_columns,
            "default_order": self.default_order,
            "auto_fill": self.auto_fill,
            "version_column": self.version_column,
            "enabled": self.enabled,
            "description": self.description,
        }
