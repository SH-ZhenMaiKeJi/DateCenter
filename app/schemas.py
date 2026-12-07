"""请求/响应模型（pydantic v2）。

契约见设计方案第三章。
"""

from __future__ import annotations

from typing import Any, Literal, Union

from pydantic import BaseModel, Field, model_validator

# 条件操作符白名单（设计方案 2.3 / 3.1）
COMPARE_OPS = {"=", "<>", ">", ">=", "<", "<="}
SET_OPS = {"in", "notIn"}
LIKE_OPS = {"like", "likeLeft"}
NULL_OPS = {"null", "notNull"}
RANGE_OPS = {"between"}

ALL_OPS = COMPARE_OPS | SET_OPS | LIKE_OPS | NULL_OPS | RANGE_OPS

Primitive = Literal["新增", "更新", "新增或更新"]


class Rule(BaseModel):
    """一条叶子条件：{field, op, value}。"""

    field: str = Field(min_length=1, description="列名，必须在可读字段内")
    op: str = Field(min_length=1, description="操作符：" + " ".join(sorted(ALL_OPS)))
    value: Any = None

    @model_validator(mode="after")
    def _check_op(self) -> "Rule":
        if self.op not in ALL_OPS:
            raise ValueError(
                f"不支持的操作符「{self.op}」，可用：{' '.join(sorted(ALL_OPS))}"
            )
        if self.op in SET_OPS and not isinstance(self.value, (list, tuple)):
            raise ValueError(f"操作符「{self.op}」的 value 必须是数组")
        if self.op in RANGE_OPS:
            if not isinstance(self.value, (list, tuple)) or len(self.value) != 2:
                raise ValueError("操作符「between」的 value 必须是 [起, 止]")
        return self


class Group(BaseModel):
    """一组条件：{logic: or, children: [...]}。整体与其它条件 AND。"""

    logic: Literal["and", "or"] = "or"
    children: list["Condition"] = Field(default_factory=list)


# 递归结构：叶子条件或条件组
Condition = Union[Rule, Group]
Group.model_rebuild()


class QueryRequest(BaseModel):
    entity: str = Field(min_length=1, description="数据实体名，如 付款申请")
    where: list[Condition] = Field(default_factory=list, description="条件列表，之间 AND")
    orderBy: str | None = Field(default=None, description="如 申请日期 DESC, id DESC")
    page: int | None = Field(default=None, ge=1, description="页码，1 起")
    pageSize: int | None = Field(
        default=None, ge=1, le=500, description="每页条数，上限 500"
    )
    select: list[str] | None = Field(default=None, description="只取这些列")
    returnTotal: bool | None = None


class SaveRequest(BaseModel):
    entity: str = Field(min_length=1, description="数据实体名")
    data: Union[dict[str, Any], list[dict[str, Any]]] = Field(
        description="单条对象或对象数组（批量上限 1000）"
    )
    primitive: Primitive = Field(default="新增", description="工作原语")


class DeleteRequest(BaseModel):
    entity: str = Field(min_length=1, description="数据实体名")
    key: Any = Field(description="联合主键的值：单列给标量，联合键给对象")


class ConnectionRequest(BaseModel):
    """管理页保存连接用。password 为空表示沿用原密文。

    original_name 用于改名：填原名称，name 填新名称。

    三种数据库共用这一个模型（db_type 决定哪些字段有意义）：
    - sqlserver / mysql：server、port、database、username、password；
    - sqlite：db_file_path 必填（由 /connection/upload-sqlite 返回），
      其余字段忽略；original_path 记录用户机器上的原始路径。

    server / database 不再强制非空由 admin/api.py 按类型校验，
    因为文件库根本没有服务器与库名。
    """

    original_name: str | None = None
    name: str = Field(default="测试连接", min_length=1, max_length=100)
    db_type: Literal["sqlserver", "mysql", "sqlite"] = "sqlserver"
    driver: str = ""
    server: str = ""
    port: int | None = Field(default=None, ge=1, le=65535)
    database: str = ""
    username: str = ""
    password: str | None = None
    options: dict[str, Any] = Field(default_factory=dict)
    # 文件数据库在 sqliteFolder 下的相对路径，如 10_0_0_5+260101120000/erp.db
    db_file_path: str | None = None
    # 用户机器上的原始路径，仅作记录
    original_path: str | None = None
    enabled: bool = True
    # 是否允许经本服务执行任意 SQL（开发/调试用）。默认关闭。
    allow_execute: bool = False


class _EntityPayload(BaseModel):
    """实体配置的字段载体：保存与「切换连接比对」共用同一份字段定义。"""

    id: int | None = None
    name: str = Field(min_length=1)
    project: str = Field(default="未分类", description="所属项目；接口名会自动加『项目名_』前缀")
    module: str = Field(default="", description="项目内的业务区块，仅作分类标签，可为空")
    connection_name: str = Field(
        default="", description="数据库连接名；留空则使用默认连接"
    )
    physical_object: str = Field(
        min_length=1,
        description="物理表/视图名。SQL 视图模式下可留空占位，此字段仍会保留以便切回",
    )
    sql_text: str | None = Field(
        default=None,
        description="SQL 视图：录入一句 SELECT，查询时当成只读临时表；留空表示普通物理表",
    )
    identity_key: list[str] = Field(default_factory=list)
    dedup_key: list[str] = Field(default_factory=list)
    dedup_index: str | None = None
    dedup_action: Literal["拒绝", "收集返回", "跳过", "更新"] = "拒绝"
    allow_query: bool = True
    allow_save: bool = False
    allow_delete: bool = False
    readable_columns: list[str] | None = None
    writable_columns: list[str] | None = None
    required_columns: list[str] = Field(default_factory=list)
    default_order: str | None = None
    auto_fill: dict[str, str] = Field(default_factory=dict)
    version_column: str | None = None
    enabled: bool = True
    description: str | None = None
    # 显式清空标记：这些列清单传空数组时视为「确实要清空」。
    # 不传则以「空 = 未提供」处理，更新时沿用库中已有值，防止
    # 页面多选框没渲染出来就把配置冲掉。
    clear_fields: list[str] = Field(default_factory=list)


class EntityRequest(_EntityPayload):
    """管理页保存实体配置用。

    id 用于定位已有配置：有 id 则更新该条（允许改名），无 id 则新增。
    """


class ConnectionCheckRequest(_EntityPayload):
    """切换连接前的结构比对：一份实体配置 + 候选连接。

    与 EntityRequest 的差别：
    - connection_name 是**候选（目标）连接**，不是接口当前已存的连接；
    - 额外带 expected_types：配置时各列的类型，用于「类型变了只提示」的比对；
    - baseline_columns：原连接上该对象的完整列清单。可读字段为空表示
      「全部列可读」，没有它就无法判断目标表少列；
    - clear_fields 无意义：比对只读不写。

    physical_object 允许为空：比对本身就是用来回答「这张表在新连接上
    还存不存在」，缺表名应当得到一条判定结论，而不是 400 校验错误。
    """

    physical_object: str = Field(
        default="", description="物理表/视图名；SQL 视图模式可留空"
    )
    expected_types: dict[str, str] = Field(
        default_factory=dict, description="配置时各列的类型（列名 → 类型名），可选"
    )
    baseline_columns: list[str] = Field(
        default_factory=list, description="原连接上该对象的完整列清单，可选"
    )
