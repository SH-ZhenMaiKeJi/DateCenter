"""AI 自动配置实体（数据表接口）。

流程：用户选一张物理表 → 读取列、唯一索引、样例行 → 连同参数说明一起
交给本地千问 → 模型输出 JSON → 校验后回填表单。

设计要点：
- 只给**建议**，不直接落库；结果回填到表单，由用户确认后再保存；
- 提示词里写清每个参数的含义与约束，避免模型编造不存在的列；
- 服务端对模型输出做硬校验（列必须真实存在、不可为空 ⊆ 可改写等），
  模型说了不算。
"""

from __future__ import annotations

import json
import logging
import re

from ..admin import inspect as inspect_mod
from ..core.config_store import STORE
from ..core.entity import Entity
from ..core.validator import validate_with_schema
from ..services import ai

log = logging.getLogger("datacentor.ai.config")

SYSTEM_PROMPT = """你是数据库接口配置专家。用户会给你一张数据库表的列定义和样例数据，
你要判断这张表应该如何配置成一个「数据表接口」。

接口配置的各参数含义如下（这是判定依据，务必逐条理解）：

1. name（接口名称）：前端调用时使用的名称。
   **命名铁律：接口名称不得暴露真实物理表名。**

   - 你要根据「业务模块」和这张表的列/样例数据，给接口起一个**业务语义名**，
     例如「付款单」「付款流水」「银行流水」「采购订单」；
   - **禁止**把物理表名或其去后缀形式直接放进接口名称
     （不能出现「申请表」「明细表」「_表」「t_」「tb_」这类痕迹）；
   - **禁止**在接口名称里加项目前缀（系统保存时会按「项目名_接口名」自动补上，
     你自己加会导致前缀重复）；
   - 名称控制在 2–8 个汉字，简洁、能看出业务含义，不要写成一句话；
   - 若接口本质是明细/子表，用「主业务+明细」这样的语义，如「采购订单明细」。

2. module（模块）：这个接口归属的业务模块。
   - 用户会在输入里给出**本次业务名**，module **严格填写该业务名**，不要自行改写或加项目名前缀；
   - 只有用户没给业务名时，才根据表名和字段推断业务模块。

3. identity_key（联合主键）：能唯一定位一行的列，单列或联合列。
   - 有自增主键（is_identity=true 的 int/bigint 列，通常叫 id）时，直接用该列；
   - 没有自增主键时，找一组能唯一定位的业务列（如 单据号+行号）；
   - 实在无法唯一定位（如纯日志追加表），给空数组 []。

4. dedup_key（防重键）：什么算「同一条记录」，用于导入去重。
   - 只有当业务上需要防重复导入时才配置，如银行流水用
     「公司名称+交易时间+对方账号+支出+收入」；
   - 普通业务表（单据表、主数据表）通常留空数组 []；
   - 配置了防重键时，dedup_action 必须有值。

5. dedup_action（命中策略）：防重键命中已有记录时怎么办，四选一：
   - 「拒绝」：撞单报错（单据新建场景）
   - 「收集返回」：重复的返回给前端，其余照常入库（批量导入流水场景）
   - 「跳过」：静默跳过，只计数
   - 「更新」：用本次数据覆盖已有记录（主数据同步场景）

6. readable_columns（可读字段）：前端能查询到哪些列。给空数组 [] 表示全部列可读，
   这是最常见的选择。只有在有明显敏感列（如密码、内部备注）时才给具体列表。

7. writable_columns（可改写字段）：**更新时**允许修改哪些列。
   - 排除：自增主键、创建时间、创建人、审批状态、流程ID、系统生成编号等；
   - 通常包含：业务内容字段（金额、日期、备注、事由等）。

8. required_columns（不可为空字段）：值不能为空的业务字段。
   - 必须是 writable_columns 的子集（硬性约束！）
   - 只放业务上必须有的字段，如 申请金额、收款单位；
   - 没有把握就留空数组 []。

9. default_order（默认排序）：如「申请日期 DESC」「登记时间 DESC」。
   一般用时间字段倒序，便于看最新数据。没有合适的就 null。

10. auto_fill（自动填）：由系统自动写入的时间列，不交给前端传值。四个键：
    - "createTime"：新增时写入当前时间 → 映射「创建时间」「登记时间」「提交时间」
      「录入时间」这类**只在新增那一刻记录一次**的时间列；
    - "createUser"：新增时写入当前操作人 → 映射「创建人」「登记人」「提交人」；
    - "updateTime"：**每次写入都更新**为当前时间 → 映射「最后更新时间」
      「修改时间」「更新时间」「更新时间戳」这类**每次改动都要刷新**的列；
    - "updateUser"：每次写入都记录操作人 → 映射「最后修改人」「修改人」「更新人」。
    判断原则：
    - 看列名语义，不要只看类型。datetime 列不一定都要自动填
      （如「申请日期」「付款日期」「期望付款日期」是业务时间，由用户填写，不能自动填）；
    - 名为「最后更新时间」「修改时间」的几乎一定是 updateTime；
    - 名为「创建时间」「登记时间」「提交时间」的几乎一定是 createTime；
    - 同一列只能出现在一个键下；
    - 没有合适的列就省略该键或给空对象 {}。
    这些列**不要**放进 writable_columns（系统自己填，前端不该传）。

11. allow_query（允许查）：通常 true。
12. allow_save（允许存）：需要前端写入时为 true；纯查询表（如银行流水导入表）为 true，
    但只读视图（如统计汇总）为 false。
13. allow_delete（允许删）：业务单据通常 false（只能作废不能删）；
    明细行、临时数据可以 true。identity_key 为空时必须为 false。

禁止事项：
- 只能使用我提供的列名，绝不能编造列名；
- required_columns 必须是 writable_columns 的子集；
- identity_key 为空时 allow_delete 必须为 false；
- auto_fill 中映射的列必须是真实存在的列，且不得与业务时间列混淆；
- **name 严禁包含物理表名、严禁带项目前缀**（项目前缀由系统保存时自动添加）；
- **module 必须等于用户给出的业务名**，不要自己另起一个。

输出格式：只输出一个 JSON 对象，不要任何解释文字、不要 markdown 代码块。
格式如下：
{
  "name": "业务语义名(不含表名、不含项目前缀)",
  "module": "用户给出的业务名",
  "identity_key": ["id"],
  "dedup_key": [],
  "dedup_action": "拒绝",
  "readable_columns": [],
  "writable_columns": ["..."],
  "required_columns": [],
  "auto_fill": {"createTime": "创建时间", "updateTime": "最后更新时间"},
  "default_order": "字段 DESC",
  "allow_query": true,
  "allow_save": true,
  "allow_delete": false,
  "reason": "一句话说明你这样配置的理由"
}"""


def _sample_for_prompt(rows: list[dict], limit: int = 5) -> list[dict]:
    """把样例行裁短，避免把大字段塞进提示词。"""
    out: list[dict] = []
    for row in rows[:limit]:
        slim: dict[str, object] = {}
        for key, value in row.items():
            text = "" if value is None else str(value)
            slim[key] = text[:60] + "…" if len(text) > 60 else value
        out.append(slim)
    return out


def build_user_prompt(
    physical_object: str,
    columns: list[dict],
    indexes: list[dict],
    sample: list[dict],
    project: str | None = None,
    business: str | None = None,
) -> str:
    """组装交给模型的信息：列定义 + 唯一索引 + 样例行（可选：所属项目 / 业务名）。

    project 与 business 的分工：
      project  —— 所属项目（如 erp）。**只作背景提示，不进接口名**，系统保存时自动加前缀；
      business —— 用户指定的业务名，直接作为 module，也是接口起名的语义依据。
    两者概念不同，不要混用（旧版本曾把 project 当 module 用，导致模块失去独立语义）。
    """
    col_lines = []
    for c in columns:
        flags = []
        if c.get("identity"):
            flags.append("自增")
        if not c.get("nullable"):
            flags.append("NOT NULL")
        suffix = f"  ({'、'.join(flags)})" if flags else ""
        col_lines.append(f"- {c['name']}  {c.get('type', '')}{suffix}")

    idx_lines = []
    for idx in indexes:
        kind = "主键" if idx.get("is_primary_key") else "唯一索引"
        idx_lines.append(f"- {kind} {idx['name']}: ({', '.join(idx['columns'])})")

    sample_rows = _sample_for_prompt(sample)
    sample_lines = []
    for row in sample_rows:
        sample_lines.append(
            "  " + json.dumps(row, ensure_ascii=False, default=str)
        )

    biz_block = ""
    if business:
        biz_block = f"""
## 业务归属
这批接口属于业务「{business}」。
- module 字段严格填写「{business}」；
- 接口 name 要基于该业务起一个语义名（如「{business}单」「{business}明细」），
  **不得包含物理表名，也不得自行添加项目前缀**。
"""
    elif project:
        biz_block = f"""
## 业务归属
该接口属于项目「{project}」下的某个业务，请根据表结构自行判断业务名填入 module。
接口 name 不得包含物理表名，也不得自行添加项目前缀（保存时系统会自动加）。
"""

    return f"""请为物理表「{physical_object}」生成数据表接口配置。
{biz_block}
## 列定义（共 {len(columns)} 列）
{chr(10).join(col_lines)}

## 唯一索引
{chr(10).join(idx_lines) if idx_lines else "（无唯一索引）"}

## 样例数据（前 {len(sample_rows)} 行，仅用于理解字段含义）
{chr(10).join(sample_lines) if sample_lines else "（无数据）"}

请严格按系统提示的格式输出 JSON。记住：
- 只能用上面列出的列名；
- required_columns 必须是 writable_columns 的子集；
- **name 不得暴露物理表名、不得带项目前缀**；
- 只输出 JSON，不要额外说明。"""


def derive_simple_name(physical_object: str) -> str:
    """从物理表名推导简洁名称（去掉架构前缀与「表」「记录」等后缀）。"""
    name = str(physical_object or "").split(".")[-1].strip()
    for suffix in ("记录表", "日志表", "明细表", "记录", "日志", "明细", "表"):
        if name.endswith(suffix) and len(name) > len(suffix):
            name = name[: -len(suffix)]
            break
    return name or physical_object


def build_interface_name(module: str, simple_name: str) -> str:
    """接口名称 = 模块名称_简洁名称。

    ⚠️ 已废弃用途：AI 配置流程**不再调用本函数**。
    它有两条硬伤，与「接口名不得暴露物理表名」的要求冲突：
      ① simple_name 来自物理表名，拼进去就把表名带出来了；
      ② 项目前缀 + 模块 + 表名 会拼出三层下划线，而「_」是项目前缀分隔符。
    保留函数体仅供存量调用与改名场景，新代码请用 _clean_interface_name()。
    """
    module = (module or "").strip()
    simple = (simple_name or "").strip()
    if not module:
        return simple
    if not simple:
        return module
    if module == simple:
        return simple
    return f"{module}_{simple}"


def _clean_interface_name(
    name: str | None,
    physical_object: str,
    module: str,
    notes: list[str],
    project: str | None = None,
) -> str:
    """把模型给的接口名清洗成「业务语义名」：剔除物理表名痕迹与项目前缀。

    模型不一定听话，所以这里做硬性兜底，而不是只靠提示词。

    ⚠️ 实现要点：**按分隔符切段比对**，而不是做子串删除。
        早先直接 `raw.replace(表名, "")` 会把「付款申请」里的「表」字一起吃掉
        （付款申请表 → 付款申请 只该删「申请表」三字，不该动业务词里的字），
        所以这里把名字按 `_` 切成段，只丢弃**整段等于**表名/表名去后缀的段。

      1. 去掉误加的项目前缀（保存时会自动加回来，这里留着会变成「erp_erp_xxx」）；
      2. 按段丢弃物理表名本体及其去后缀形式（如「付款申请表」「付款申请」这类段）；
      3. 清掉多余的下划线、首尾空格；
      4. 若清洗后为空，退回用模块名兜底，并记 note 让用户自己确认。

    返回最终接口名（**不含项目前缀**）。
    """
    raw = str(name or "").strip()
    phys = str(physical_object or "").strip()
    phys_short = derive_simple_name(phys)
    mod = str(module or "").strip()

    changed_from = raw

    if not raw:
        # 模型没给名字：用模块名兜底，这比用物理表名安全
        notes.append("模型未给出接口名，已用业务名兜底，请自行确认")
        return mod or phys_short

    # ① 去掉项目前缀（与 with_project_prefix 保持一致：只认开头）
    if project:
        prefix = str(project).strip() + "_"
        if prefix != "_" and raw.startswith(prefix):
            raw = raw[len(prefix):].strip()
            notes.append(f"已去掉重复的项目前缀「{prefix}」")

    # ② 按 "_" 切段，丢弃"整段就是物理表名"的段
    #    表名的几种等价写法都要覆盖：完整表名、去后缀、带架构前缀的表名
    表名变体 = {
        phys,
        phys.split(".")[-1] if phys else "",
        phys_short,
    }
    表名变体 = {t for t in 表名变体 if t}
    segs = [s for s in raw.split("_") if s]
    保留 = [s for s in segs if s not in 表名变体]
    if len(保留) != len(segs):
        去掉的 = [s for s in segs if s in 表名变体]
        notes.append("已从接口名中移除物理表名「" + "、".join(去掉的) + "」")
        raw = "_".join(保留)

    # ③ 清理分隔符残留（「_付款」「付款_」「付款__单」）
    raw = re.sub(r"_+", "_", raw).strip("_").strip()

    if not raw:
        raw = mod or phys_short
        notes.append("去除物理表名后接口名为空，已改用业务名兜底，请自行确认")

    if changed_from and raw != changed_from:
        notes.append(f"接口名称由「{changed_from}」修正为「{raw}」")
    return raw



def _sanitize(result: dict, entity: Entity, columns: list[dict]) -> tuple[dict, list[str]]:
    """对模型输出做硬校验与修正，返回 (清洗后配置, 修正说明)。

    模型给出的列名一律经过真实列清单过滤，绝不信任模型自述。
    """
    names = {c["name"] for c in columns}
    notes: list[str] = []

    def keep_only_known(values) -> list[str]:
        if not isinstance(values, list):
            return []
        kept: list[str] = []
        dropped: list[str] = []
        for v in values:
            if not isinstance(v, str):
                continue
            if v in names and v not in kept:
                kept.append(v)
            elif v not in names:
                dropped.append(v)
        if dropped:
            notes.append(f"已剔除不存在的列：{', '.join(dropped)}")
        return kept

    identity = keep_only_known(result.get("identity_key"))
    writable = keep_only_known(result.get("writable_columns"))
    required = keep_only_known(result.get("required_columns"))
    readable = keep_only_known(result.get("readable_columns"))
    dedup = keep_only_known(result.get("dedup_key"))

    # 不可为空必须是可改写的子集
    bad_required = [c for c in required if c not in writable]
    if bad_required:
        notes.append(
            f"不可为空字段不在可改写字段内，已移出：{', '.join(bad_required)}"
        )
        required = [c for c in required if c in writable]

    # 标识列不能出现在可改写字段
    identity_color = {c["name"] for c in columns if c.get("identity")}
    hit_identity = [c for c in writable if c in identity_color]
    if hit_identity:
        notes.append(f"自增主键不能改写，已移出：{', '.join(hit_identity)}")
        writable = [c for c in writable if c not in identity_color]
        required = [c for c in required if c not in identity_color]

    # 无联合主键时必须禁止删除
    allow_delete = bool(result.get("allow_delete", False))
    if not identity and allow_delete:
        notes.append("无联合主键，已强制关闭「允许删」")
        allow_delete = False

    # 防重键存在时命中策略必须有值
    action = result.get("dedup_action") or "拒绝"
    if action not in ("拒绝", "收集返回", "跳过", "更新"):
        notes.append(f"命中策略「{action}」无效，已改为「拒绝」")
        action = "拒绝"
    if not dedup:
        action = "拒绝"

    order = result.get("default_order")
    if order is not None:
        if not isinstance(order, str) or not order.strip():
            order = None
        else:
            first = order.strip().split()[0]
            if first not in names:
                notes.append(f"排序字段「{first}」不存在，已忽略默认排序")
                order = None

    # auto_fill：只保留真实存在的列，同一列不得被映射两次，
    # 且自动填的列应从可改写字段中移除（系统自己写，前端不该传）。
    auto_fill: dict[str, str] = {}
    raw_fill = result.get("auto_fill")
    if isinstance(raw_fill, dict):
        used_cols: set[str] = set()
        for key in ("createTime", "createUser", "updateTime", "updateUser"):
            col = raw_fill.get(key)
            if not isinstance(col, str) or not col.strip():
                continue
            col = col.strip()
            if col not in names:
                notes.append(f"自动填列「{col}」不存在，已忽略")
                continue
            if col in used_cols:
                notes.append(f"自动填列「{col}」被重复映射，已忽略重复项")
                continue
            used_cols.add(col)
            auto_fill[key] = col

        if auto_fill:
            removed = [c for c in writable if c in auto_fill.values()]
            if removed:
                notes.append(
                    f"自动填的列不应由前端写入，已从可改写字段移除：{', '.join(removed)}"
                )
                writable = [c for c in writable if c not in auto_fill.values()]
                required = [c for c in required if c not in auto_fill.values()]

    cleaned = {
        "name": str(result.get("name") or entity.name).strip()[:100],
        "module": str(result.get("module") or entity.module or "未分类").strip()[:60],
        "identity_key": identity,
        "dedup_key": dedup,
        "dedup_action": action,
        "readable_columns": readable,
        "writable_columns": writable,
        "required_columns": required,
        "auto_fill": auto_fill,
        "default_order": order,
        "allow_query": bool(result.get("allow_query", True)),
        "allow_save": bool(result.get("allow_save", True)),
        "allow_delete": allow_delete,
        "reason": str(result.get("reason") or "").strip()[:300],
    }
    return cleaned, notes


def suggest(
    physical_object: str,
    sample_rows: int = 5,
    project: str | None = None,
    business: str | None = None,
) -> dict:
    """分析一张物理表，返回 AI 建议的接口配置。

    两个入参职责不同，**不要混用**：
      project  —— 所属项目（如 erp）。仅作背景信息传给模型，**不参与命名**：
                  保存时由 with_project_prefix() 统一加「项目名_」前缀。
      business —— 用户填的业务名（如「付款申请」）。它同时是：
                  ① module 的值（业务模块）；
                  ② 给模型起接口名的语义依据。

    接口名一律由模型生成**业务语义名**，刻意不拼接物理表名——
    物理表名属于内部实现细节，不应通过接口名暴露给前端使用者。
    """
    from ..db import sqlite as _sqlite

    default_name = _sqlite.resolve_default_connection_name()
    config = STORE.get_connection(default_name) if default_name else None
    if not config:
        from ..errors import AppError

        raise AppError(
            400, "CONNECTION_NOT_CONFIGURED", "尚未配置数据库连接，请先到「数据库连接」页填写"
        )

    inspected = inspect_mod.inspect_object(config, physical_object, top=sample_rows)
    columns = inspected["columns"]
    indexes = inspected["indexes"]
    sample = inspected["sample"]

    biz = (business or "").strip() or None
    user_prompt = build_user_prompt(
        physical_object, columns, indexes, sample, project=project, business=biz
    )
    log.info(
        "AI 配置请求：%s（%d 列，%d 行样例，项目=%s，业务=%s）",
        physical_object,
        len(columns),
        len(sample),
        project or "未指定",
        biz or "未指定",
    )

    raw = ai.chat(
        SYSTEM_PROMPT,
        user_prompt,
        temperature=0.0,
        max_tokens=4096,
        timeout=180.0,
    )
    parsed = ai.extract_json(raw)

    # 占位实体：只用于清洗时比对名称等，不落库
    placeholder = Entity(
        name=parsed.get("name") or physical_object,
        module=parsed.get("module") or "",
        physical_object=physical_object,
    )
    cleaned, notes = _sanitize(parsed, placeholder, columns)

    # ---- 命名与模块 ----
    # 规则变更（重要）：
    #   旧逻辑把 project 直接塞进 module，并用「模块_物理表名」机械拼接接口名，
    #   结果接口名里带出了真实的物理表名（如「付款申请_付款申请表」），
    #   既暴露内部实现细节，又让 module 变成 project 的副本、失去独立语义。
    #   现在改为：
    #     module = 用户填的业务名（没有就沿用模型推断的）；
    #     接口名 = 模型起的业务语义名，**不带物理表名、不带项目前缀**；
    #     项目前缀留给保存流程（with_project_prefix）统一添加。
    simple = derive_simple_name(physical_object)
    if biz:
        cleaned["module"] = biz
    cleaned["name"] = _clean_interface_name(
        cleaned.get("name"), physical_object, cleaned["module"], notes, project
    )
    cleaned["simple_name"] = simple

    # 用最终配置跑一次配置校验，把问题一并回给前端
    probe = Entity(
        name=cleaned["name"],
        module=cleaned["module"],
        physical_object=physical_object,
        identity_key=cleaned["identity_key"],
        dedup_key=cleaned["dedup_key"],
        dedup_action=cleaned["dedup_action"],
        allow_query=cleaned["allow_query"],
        allow_save=cleaned["allow_save"],
        allow_delete=cleaned["allow_delete"],
        readable_columns=cleaned["readable_columns"],
        writable_columns=cleaned["writable_columns"],
        required_columns=cleaned["required_columns"],
        auto_fill=cleaned.get("auto_fill") or {},
        default_order=cleaned["default_order"],
    )
    issues = [i.to_dict() for i in validate_with_schema(probe, columns, indexes)]

    return {
        "success": True,
        "physical_object": physical_object,
        "project": (project or "").strip() or None,
        # 业务名回传，前端据此显示"业务 → 模块 → 接口名"的对照
        "business": biz,
        "suggestion": cleaned,
        "notes": notes,
        "issues": issues,
        "model": ai.ai_config()["model"],
        "columns_count": len(columns),
        "sample_rows": len(sample),
    }
