"""自然语言 → SQL（本地千问）。

设计取舍：
- **只出 SQL，不直接执行**：生成结果回填到脚本框，由用户确认后再点执行。
  自然语言理解有误差，越权改数据这种后果不该由一句模糊描述触发。
- **结构信息来自真实库**：把表名、列名、类型塞进提示词，并要求"只能使用给定名字"，
  否则模型很容易编出库里不存在的列。
- **按方言说话**：SQL Server / MySQL / SQLite 的分页、字符串拼接、日期函数都不同，
  提示词里明确目标方言。
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime

from ..db import dialect
from ..errors import AppError
from . import ai as ai_service

log = logging.getLogger("datacentor.nl2sql")

# 选表重试的上限与单表预算。
#
# 流程是"逐表尝试、命中即停"：每张候选表单独建字典，能解释用户说的值就采用它。
# 所以这里的数字是**最坏情况**的保护，正常情况下第一张表就命中、只花 1 次时间。
PICK_MAX_TABLES = 6
PICK_TABLE_SECONDS = 2.5

# 本地千问"主动放弃"的标记。
#
# 小型本地模型写不了可靠的 CTE 多步查询：同比/环比、
# 先汇总再二次筛选这类问题，它要么写成错的多层子查询，要么算错口径。
# 与其让它硬凑出一份看着像样、结果却不可信的 SQL，不如让它**明确弃权**，
# 由上层直接转给云端模型（DeepSeek）来做。
DECLINE_TOKEN = "-- NEED_CLOUD"

def is_decline(sql: str) -> bool:
    """模型是否在主动弃权（要求转云端处理）。

    认两种情况：
      - 只输出弃权标记本身（`-- NEED_CLOUD`，可能带前后空白/分号）；
      - 输出里含 `NEED_CLOUD` 字样（模型有时会写成注释夹在其他内容里）。
    """
    text = str(sql or "").strip()
    if not text:
        return False
    if "NEED_CLOUD" in text.upper():
        return True
    return text.replace("-", "").replace(";", "").strip() == ""


# 多步查询的结构特征：出现这些，说明本地小模型很可能写错口径。
#
# 为什么不靠模型"自觉弃权"：实测它经常认为自己能写，然后给出
# "语法能跑、数字全错"的 SQL（例如用 `LEFT(月份,2)` 当关联键，
# 去年 `25年01月` 与今年 `26年01月` 永不相等，今年的数据整列变 0）。
# 这种错误光看 SQL 表面看不出来，跑起来也不报错——只能靠结构判断拦下。
_COMPLEX_PATTERNS = [
    (re.compile(r"\bWITH\b\s+\w+\s+AS\s*\(", re.I), "CTE"),
    (re.compile(r"\bUNION\b", re.I), "UNION"),
    (re.compile(r"\b(LAG|LEAD|ROW_NUMBER|RANK|DENSE_RANK|NTILE)\s*\(", re.I), "窗口函数"),
    (re.compile(r"\bOVER\s*\(", re.I), "窗口函数"),
    (re.compile(r"\bFULL\s+(OUTER\s+)?JOIN\b", re.I), "全外连接"),
]


def complexity_reasons(sql: str) -> list[str]:
    """列出这条 SQL 里属于"多步查询"的结构特征（空列表表示简单查询）。"""
    text = str(sql or "")
    return [label for pattern, label in _COMPLEX_PATTERNS if pattern.search(text)]


def is_too_complex(sql: str) -> bool:
    """是否复杂到本地模型不可信。

    判断标准：**出现 2 个以上 CTE，或用了 UNION、窗口函数、FULL OUTER JOIN**。
    这类查询本地小模型会写出"能跑但算错"的结果，程序直接拦下转云端，
    不依赖模型自己判断。

    注意：**两条以上 CTE** 是核心信号——多步对比（去年月度 + 今年月度）
    必然拆成多个 CTE，而这正是本地模型最容易写错口径的地方。
    """
    text = str(sql or "")
    if not text.strip():
        return False

    cte_count = len(re.findall(r"\bWITH\b\s+\w+\s+AS\s*\(", text, re.I))
    # 逗号分隔的后续 CTE：`), 今年月度 AS (`
    if cte_count:
        extra = len(re.findall(r"\)\s*,\s*\w+\s+AS\s*\(", text, re.I))
        cte_count += extra
    if cte_count >= 2:
        return True
    if re.search(r"\bUNION\b", text, re.I):
        return True
    if re.search(r"\b(LAG|LEAD|ROW_NUMBER|RANK|DENSE_RANK|NTILE)\s*\(", text, re.I):
        return True
    if re.search(r"\bFULL\s+(OUTER\s+)?JOIN\b", text, re.I):
        return True
    return False


DIALECT_HINTS = {
    dialect.SQLSERVER: (
        "SQL Server（T-SQL）。分页用 ORDER BY ... OFFSET n ROWS FETCH NEXT m ROWS ONLY；"
        "字符串拼接用 +；取当前时间用 GETDATE()；取前 N 行用 SELECT TOP n。"
    ),
    dialect.MYSQL: (
        "MySQL 8。分页用 LIMIT n OFFSET m；字符串拼接用 CONCAT()；"
        "取当前时间用 NOW()；标识符用反引号。"
    ),
    dialect.SQLITE: (
        "SQLite。分页用 LIMIT n OFFSET m；字符串拼接用 ||；取当前时间用 datetime('now')。"
    ),
}

SYSTEM_PROMPT = """你是一个 SQL 脚本 Agent：用户描述需求，你给出可以直接粘贴执行的 SQL 脚本。

## 你能产出什么
**不只是 SELECT**。按用户需要给出合适的脚本形态：
- 查询：`SELECT ...`
- 带计时/统计：`SET STATISTICS TIME ON; <查询>; SET STATISTICS TIME OFF`
- 带统计 IO：`SET STATISTICS IO ON; ...; SET STATISTICS IO OFF`
- 执行计划：`SET SHOWPLAN_TEXT ON; ...`（或 `SET STATISTICS PROFILE ON`）
- 变量与流程：`DECLARE @x INT = ...; IF ...; WHILE ...`
- 临时表/CTE/窗口函数/存储过程调用：`EXEC 过程名 @参数=...`
- 用户明确要求改数据时才写 `INSERT`/`UPDATE`/`DELETE`，并且**必须带 WHERE**
- 用户明确要求改结构时才写 `CREATE`/`ALTER`/`DROP`

**判断依据是用户怎么说**：他说"带计时"就给 SET STATISTICS TIME；
他说"看看执行计划"就给 SHOWPLAN；他没说就只给查询，不要自作主张加东西。

## 硬规则
1. 只能使用「库结构」里列出的表名和列名，**绝不能编造**不存在的名字。   库结构每行形如 `- 银行日志：编号 => 文本，金额 => 数字，...`：
   「- 」后面、冒号前面的那一段就是**完整的表名**，原样照抄即可，
   不要添加任何后缀（如「（视图）」）、不要加库名前缀。
   列名必须是冒号后面列表里的词，一个字都不能改。
2. 「列名 => 类型」里的 `=> 文本/数字/日期` 只是给你看的说明：
   **SQL 里只能写列名本身**，绝不能把类型或 `=>` 写进 SQL，
   也不能写成 `[仓库[文本]]` 这种形式（错误示例）。
3. 输出**纯 SQL 脚本正文**，不要解释、不要 markdown 代码块围栏。
   多条语句用分号分隔，按执行顺序排列（如 SET ... ON; 查询; SET ... OFF）。
4. 默认只写查询。**改数据/改结构的语句只在用户明确要求时才写**，
   且写操作必须带 WHERE 条件，绝不能写无条件的 DELETE/UPDATE。
5. 用户说的表/列如果与库内名字接近但不完全一致，选最接近的库内真实名字。
6. **涉及多步查询时，优先使用 CTE（`WITH ... AS (...)`）组织**，不要写嵌套子查询。
   "多步"包括：先按不同条件分别汇总再合并（如同比/环比对比、多期间对比）、
   需要先算中间结果再二次筛选/排名、同一份中间结果被多处引用。
   - 写成 `WITH A AS (...), B AS (...) SELECT ... FROM A JOIN B ON ...`，
     每个 CTE 只做一件事，命名用能看懂的中文（如 `去年月度`、`今年月度`）；
   - 比嵌套子查询可读得多，也好排查；数据库执行计划不会因此变差；
   - CTE 之间不要重复扫描同一张大表，能在 SELECT 里一次算完的不要拆两个 CTE。
   - **如果你判断这是多步查询、而你没有把握写对，请直接输出
     `-- NEED_CLOUD` 这一行，不要硬凑**（详见第 8 条）。
7. 用户没要求排序时，可以加排序便于查看，但必须**合法**：
   - 明细查询（SELECT 多列）→ 可按日期倒序；
   - **聚合查询（SUM/COUNT/AVG…）→ 绝不能 ORDER BY 没被聚合的列**。
     `SELECT SUM(金额) ... ORDER BY 开票日期` 会直接报错
     （SQL Server：列不在聚合函数或 GROUP BY 中）。
     聚合查询要么不加 ORDER BY，要么按聚合结果或分组的列排序。
   只返回一行结果时（如单个 SUM）**不要加 ORDER BY**。
8. **可以主动弃权**：出现下面任一情况，请**只输出一行** `-- NEED_CLOUD`：
   - 需要**两个及以上 CTE** 才能写清（如"去年月度"+"今年月度"再关联对比）；
   - 涉及同比/环比/占比/排名等**二次计算**（先聚合出中间结果，再对它运算）；
   - 需要 UNION 合并多个查询结果；
   - 你自己都觉得"大概能跑，但口径可能不对"。
   **判断标准：要不要先算出一个中间结果、再算第二遍**——凡是这种一律弃权，
   不要试图一次写出来。上层会自动转给能力更强的模型。
   宁可弃权，也不要给用户一份看着像样、数字却错的结果。
9. 如果没有任何表能支持用户的需求，就返回一句 SELECT '无法匹配' AS 提示，不要硬凑。
10. 时间条件必须用「当前日期」段落给的年份。
    标了「文本」的列（如「月份」存的是 `26年06月`）**不能**直接和 '2026-01'
    这种标准日期字符串比较；要么按它自己的写法匹配（如 `LIKE '26年0%'`），
    要么改用标了「日期」的列（如「开票日期」）做日期运算。
11. 表下面若有「用户对这张表的说明（**必须遵守**）」，那是表的所有者写的业务约定，
    **优先级高于你的常识判断**（但低于「具体数据值」段落——那里是查库得来的真实取值）。
    典型情况：
    - 说明写「销量一般默认是统计金额」→ 用户说"销量"时聚合**金额**，不要用数量；
    - 说明写「某列大量重复不能用于汇总」→ 绝不能 SUM 该列；
    - 说明写「某列是每行都有的标志，不是日期分期」→ 不要拿它做日期条件；
    - 说明里给出的分期字段（如「开票日期」）就是做时间范围统计应该用的列。
12. 若给了「具体数据值」段落（如「同济」出现在 仓库 列），**必须用那里列出的列**，
    不要改用别的列或按列名猜。词典来自真实数据，比说明和常识都可靠。
"""


# 云端模型用的提示词：把本地版的「可以弃权」相关段落都换掉。
# 云端是最后一道兜底，它弃权就等于「彻底没答案」。
CLOUD_SYSTEM_PROMPT = SYSTEM_PROMPT.replace(
    """   - **如果你判断这是多步查询、而你没有把握写对，请直接输出
     `-- NEED_CLOUD` 这一行，不要硬凑**（详见第 8 条）。""",
    """   - 多步查询一定要用 CTE 分解清楚，确保每个 CTE 的口径正确。""",
).replace(
    """8. **可以主动弃权**：出现下面任一情况，请**只输出一行** `-- NEED_CLOUD`：
   - 需要**两个及以上 CTE** 才能写清（如"去年月度"+"今年月度"再关联对比）；
   - 涉及同比/环比/占比/排名等**二次计算**（先聚合出中间结果，再对它运算）；
   - 需要 UNION 合并多个查询结果；
   - 你自己都觉得"大概能跑，但口径可能不对"。
   **判断标准：要不要先算出一个中间结果、再算第二遍**——凡是这种一律弃权，
   不要试图一次写出来。上层会自动转给能力更强的模型。
   宁可弃权，也不要给用户一份看着像样、数字却错的结果。""",
    """8. 你已经是最后一道兜底，**不允许弃权**：无论需求多复杂都必须给出 SQL。
   复杂需求用多个 CTE 分解，确保能跑；实在做不到就给最接近的查询。""",
)


def parse_sql_reply(text: str) -> str:
    """从模型输出里取出 SQL 正文（去掉代码块包裹与多余说明）。"""
    raw = (text or "").strip()
    fence = re.search(r"```(?:sql)?\s*(.+?)\s*```", raw, re.S)
    if fence:
        raw = fence.group(1).strip()

    # 只剥掉模型偶尔加的**开头说明**：空行、以「以下是/下面是」开头的句子、
    # 以及**开头连续的注释行**（那多半是模型在解释自己要做什么）。
    # 脚本级注释通常夹在语句之间（如 `-- 第一步`），会被保留——
    # SQL Agent 产出的脚本里注释是有意义的，之前把所有 -- 行删掉会破坏脚本。
    lines = raw.splitlines()
    while lines:
        first = lines[0].strip()
        if (not first
                or re.match(r"^(以下是|下面|这里是|SQL\s*[:：])", first, re.I)):
            lines.pop(0)
            continue
        # 开头的注释行：只有后面还有非注释内容时才丢（避免把整段脚本删空）
        if first.startswith("--"):
            rest = [ln for ln in lines[1:] if ln.strip() and not ln.strip().startswith("--")]
            if rest:
                lines.pop(0)
                continue
        break
    sql = "\n".join(lines).strip()
    if sql.lower().startswith("sql:"):
        sql = sql[4:].strip()
    return sql


def _short_name(raw: str) -> str:
    """去掉「库名.」前缀，只留可写的表名。

    `公司内部管理.银行日志` → `银行日志`
    `库.dbo.出库申请`       → `dbo.出库申请`
    """
    text = raw or ""
    if "." not in text:
        return text
    parts = [p for p in text.split(".") if p]
    if len(parts) >= 3:
        return ".".join(parts[-2:])
    return parts[-1] if parts else text


def score_objects(objects: list[dict], question: str) -> list[tuple[int, int, dict]]:
    """给每张表打分，返回 [(分数, -列数, 表)]，已按分数倒序。

    打分：
    - 表名整串出现在问句里                     +100
    - 表名的**双字词**出现在问句里（每个 +15）  +  「销售开票明细」遇到「销量」，能靠"销售""开票"加分
    - 列名出现在问句里                         +20
    - 表名单字在问句里（弱信号）               +3

    按双字词加分是关键：中文表名和用户口语很少整串一致
    （用户说「销量」，表叫「销售开票明细」），只按"有没有公共字"给固定分
    会让几十张表全部并列，排序退化成"列数少的优先"，定位必然不准。
    """
    q = (question or "").strip()
    scored: list[tuple[int, int, dict]] = []
    for obj in objects:
        base = _short_name(obj.get("name") or "").split(".")[-1]
        if not base:
            continue
        score = 0
        if base in q:
            score += 100
        else:
            # 表名的双字片段在问句里出现 → 说明语义相近
            bigrams = {base[i:i + 2] for i in range(len(base) - 1)}
            hit_bigrams = sum(1 for bg in bigrams if len(bg) == 2 and bg in q)
            score += hit_bigrams * 15
            if not hit_bigrams and any(ch in q for ch in base):
                score += 3

        for c in obj.get("columns") or []:
            if c and str(c) in q:
                score += 20
        scored.append((score, -len(obj.get("columns") or []), obj))
    scored.sort(key=lambda x: (-x[0], -x[1]))
    return scored


def select_relevant(objects: list[dict], question: str, limit: int = 25) -> list[dict]:
    """按用户问题挑出最相关的表，避免把几十张表一股脑塞给模型。

    全都不相关时退回「列数少的前 N 张」——通常是新建的干净表。
    """
    q = (question or "").strip()
    if not q:
        return objects[:limit]
    scored = score_objects(objects, q)
    picked = [o for s, _n, o in scored if s > 0][:limit]
    if not picked:
        picked = [o for _s, _n, o in scored[:limit]]
    return picked


def has_name_hint(objects: list[dict], question: str) -> bool:
    """问题里是否**明确点了表名或完整列名**。

    只有这两种情况算"有线索"：
    - 表名整串出现在问题里（如「银行日志」）；
    - 某个列名整串出现在问题里（如「公司名称」）。

    单字/片段命中（如「中信」碰巧是表名的一部分）**不算**——
    否则用户说数据值「某某中信」时会被误判成提到了表。

    没有线索时，用户多半在说**数据值**（如「甲公司」「乙公司」），
    这类词在表名/列名里根本找不到，靠打分挑表会挑错。
    """
    q = (question or "").strip()
    if not q:
        return False
    for obj in objects:
        base = _short_name(obj.get("name") or "").split(".")[-1]
        if base and len(base) >= 2 and base in q:
            return True
        for col in obj.get("columns") or []:
            if col and len(str(col)) >= 2 and str(col) in q:
                return True
    return False


# 日期/时间类类型（可参与日期运算），其余一律视为不可做日期运算
_DATE_TYPES = (
    "date", "datetime", "datetime2", "smalldatetime", "datetimeoffset", "time", "timestamp",
)
_NUMERIC_TYPES = (
    "int", "bigint", "smallint", "tinyint", "decimal", "numeric", "money",
    "smallmoney", "float", "real", "bit",
)


def _type_hint(type_name: str) -> str:
    """把列类型归成 AI 好理解的短标签。"""
    t = str(type_name or "").lower()
    if not t:
        return ""
    if any(x in t for x in _DATE_TYPES):
        return "日期"
    if any(t.startswith(x) or x in t for x in _NUMERIC_TYPES):
        return "数字"
    return "文本"


def build_schema_text(
    objects: list[dict],
    limit_objects: int = 25,
    notes: dict[str, str] | None = None,
    routines: list[dict] | None = None,
    routine_notes: dict[str, str] | None = None,
    pinned_routines: list[str] | None = None,
) -> str:
    """把库结构压成提示词文本。

    表名只给简短名（去掉库名前缀）——模型看到 `公司内部管理.银行日志` 时，
    容易把整串当表名，或自己拼出一个库里不存在的混血名字。

    列带上**类型标签**：不然模型会把 varchar 的「月份」（存的是 `26年06月`）
    当成日期列，写出 `月份 >= '2024-01'` 这种必然查不到的 SQL。

    格式刻意用 `列名 => 类型` 而不是 `列名[类型]`：
    后者会让模型把方括号当成表名的一部分，生成 `[仓库[文本]]` 这种非法标识符（实测踩过）。

    notes：{表短名: 用户写的说明}。**说明必须一并提交给模型**——
    用户在里面写的业务约定（如"销量默认指金额""发票金额不能汇总"）
    是模型判断聚合列的唯一依据，只用来排序就丢了最重要的信息。

    routines：库里的存储过程与函数（名字 + 参数，不含定义正文）。
    告诉模型"有这些东西可用"就够了——它不该去猜实现细节。
    """
    notes = notes or {}
    lines: list[str] = []
    for obj in objects[:limit_objects]:
        raw = obj.get("name") or ""
        if not raw:
            continue
        name = _short_name(raw)
        cols = obj.get("columns") or []
        types = obj.get("column_types") or {}
        pieces = []
        for c in cols[:40]:
            tag = _type_hint(types.get(c, ""))
            pieces.append(f"{c} => {tag}" if tag else str(c))
        # **不标注**是表还是视图：对生成 SQL 没有价值，反而会诱导模型
        # 把「（视图）」当成表名的一部分，生成 `FROM [销售开票明细（视图）]`
        # 这种不存在的表（实测踩过）。
        lines.append(f"- {name}：" + "，".join(pieces))

        note = (notes.get(name) or "").strip()
        if note:
            # 缩进挂在表的下面，模型能看出这是"这张表的业务说明"
            indented = "\n".join("  " + ln for ln in note.splitlines() if ln.strip())
            lines.append(f"  用户对这张表的说明（**必须遵守**）：\n{indented}")

    # 存储过程与函数：只给名字和参数，**不给实现正文**。
    # 用户给它们写的说明（routine_notes）会挂在对应条目下面——
    # 这类说明**不参与定表**（函数不能 FROM），只帮 AI 判断什么时候该调用。
    if routines:
        routine_notes = routine_notes or {}
        pinned_names = set(pinned_routines or [])

        def _routine_block(items: list[dict]) -> list[str]:
            # 勾选过的排前面：列表长时也先展示用户关心的那些
            ordered = sorted(
                items,
                key=lambda r: (0 if r.get("name") in pinned_names else 1, r.get("name") or ""),
            )
            out: list[str] = []
            for r in ordered[:40]:
                params = "，".join(
                    f"{p.get('name') or ''} {p.get('type') or ''}".strip()
                    for p in (r.get("params") or [])
                )
                tail = "（返回表）" if r.get("returns") == "table" else ""
                star = "★ " if r.get("name") in pinned_names else ""
                out.append(f"- {star}{r['name']}({params}){tail}")
                note = (routine_notes.get(r["name"]) or "").strip()
                if note:
                    indented = "\n".join("  " + ln for ln in note.splitlines() if ln.strip())
                    out.append(f"  {indented}")
            return out

        lines.append("")
        lines.append("## 可用的函数与存储过程")
        lines.append("需要时可以调用它们，调用方式按你对该数据库的了解来写。")
        lines.append("（带 ★ 的是用户标注过常用/重要的，优先考虑；下面的说明是用户的解释）")
        procs = [r for r in routines if r.get("kind") == "procedure"]
        funcs = [r for r in routines if r.get("kind") != "procedure"]
        if funcs:
            lines.append("函数：")
            lines.extend(_routine_block(funcs))
        if procs:
            lines.append("存储过程：")
            lines.extend(_routine_block(procs))
    return "\n".join(lines)


def _today_block(now: datetime | None = None) -> str:
    """给提示词注入当前日期。

    模型不知道"今天"是哪天，不给的话会把「今年」猜成训练语料里的年份
    （实测把 2026 年猜成了 2024 年），生成的日期条件直接查不到数据。
    """
    today = now or datetime.now()
    quarter = (today.month - 1) // 3 + 1
    first_month = (quarter - 1) * 3 + 1
    return (
        f"## 当前日期\n"
        f"今天是 {today:%Y-%m-%d}（{today.year} 年）。"
        f"「今年」= {today.year} 年；「去年」= {today.year - 1} 年；"
        f"「本月」= {today.year}-{today.month:02d}；"
        f"「今年第 {quarter} 季度」= {today.year}-{first_month:02d} 至 "
        f"{today.year}-{first_month + 2:02d}。\n"
        f"涉及日期时**必须**用这个基准，不要用其它年份。"
    )


DESCRIBE_PROMPT = """你在帮用户给数据库表写一句说明，供以后的查询检索使用。

要求：
1. 只输出一句中文说明，30-60 字，不要换行、不要引号、不要 markdown；
2. 说清楚"这张表装什么数据、典型用途"，用业务语言而不是表结构术语；
3. **重点看样例数据**：从真实取值判断业务含义
   （如「仓库」列出现"一店/二店"说明是网点，「生产厂家」出现"某品牌"说明是产品维度）；
4. 如果从列名和样例能看出关键维度（公司/医院/产品/日期/金额），点出最关键的 1-2 个；
5. 若发现某列大量重复、或像"标志位"，也可在说明里提醒"不能用于汇总"；
6. 看不出用途就诚实写"用途不明确，需要人工补充"，不要编造。
"""


ANSWER_PROMPT = """用户问了一个数据问题，系统已经用 SQL 查出了结果，请你直接回答用户。

**输出格式**：你可以用少量 HTML 标签排版，让结论醒目、易读。
- 可用标签：`<b>` `<strong>` `<br>` `<span class="hl">` `<ul>` `<li>`
  `<table>` `<thead>` `<tbody>` `<tr>` `<th>` `<td>` `<code>`
- **数字用 `<span class="hl">…</span>` 包起来**（会高亮放大显示）
- 表格只在**确实适合**时用（如多个分组的多列结果），且必须是
  `<table><thead><tr><th>…</th></tr></thead><tbody>…</tbody></table>` 的规整结构
- 不要用 `<script>`、`<style>`、`<iframe>`、行内 `style=`、外部链接、
  也不要输出 `<html>`/`<body>` 外壳——只给局部片段

内容要求：
1. **开门见山给结论**：第一句就把答案说清楚（如「同济 10 月销量为
   <span class="hl">1,411,686.00</span> 元」），不要"根据查询结果…"这类铺垫；
2. 数字按中文习惯加千位分隔，金额保留 2 位小数；
3. **只根据给出的数据作答**，数据里没有的信息不要编造；
4. 结果为空或全为 NULL 时，明确说"没有查到符合条件的数据"，
   并提示可能原因（如该时段无记录），不要说成 0 除非确实是 0；
5. 最多两三句，不要罗列计算过程，不要重复 SQL。
"""


def answer_with_result(
    question: str,
    sql: str,
    columns: list[str],
    rows: list[dict],
    connection_name: str = "",
) -> str:
    """把查询结果按 dataTable 形式交给 AI，让它用自然语言回答用户提问。"""
    # 把结果渲染成紧凑的表格文本（列名 + 每行），比 JSON 省 token 也更好读
    lines = [" | ".join(str(c) for c in columns)]
    for row in (rows or [])[:50]:
        cells = []
        for c in columns:
            v = row.get(c)
            cells.append("" if v is None else str(v))
        lines.append(" | ".join(cells))
    table_text = "\n".join(lines)

    user_prompt = (
        f"用户提问：{question}\n\n"
        f"查询结果（{len(rows or [])} 行）：\n{table_text}\n\n"
        "请用一两句话直接回答用户。"
    )
    try:
        text = ai_service.chat(
            ANSWER_PROMPT, user_prompt, temperature=0.1, max_tokens=400
        )
    except ai_service.AIError as exc:
        raise AppError(503, "AI_UNAVAILABLE", f"AI 解读失败：{exc}") from exc

    return (text or "").strip()


def describe_table(
    table: str,
    columns: list[str],
    samples: list[dict],
    connection_name: str = "",
) -> str:
    """让 AI 给一张表写简要说明（生成后由用户修改确认）。

    样例取最近十几行：5 行经常看不出业务含义（数据有重复、空值、或前几行恰好同质），
    15 行能覆盖更多取值组合，生成的说明通常更贴业务。
    每行会截断到 300 字符，避免超长二进制/备注把提示词撑爆。
    """
    col_text = "、".join(str(c) for c in columns[:40])
    sample_lines = []
    for row in (samples or [])[:15]:
        try:
            sample_lines.append(
                json.dumps(row, ensure_ascii=False, default=str)[:300]
            )
        except Exception:  # noqa: BLE001
            continue

    user_prompt = (
        f"表名：{_short_name(table)}\n"
        f"列：{col_text}\n"
        f"最近 {len(sample_lines)} 行样例数据：\n"
        + ("\n".join(sample_lines) if sample_lines else "（无）")
    )
    try:
        text = ai_service.chat(DESCRIBE_PROMPT, user_prompt, temperature=0.2, max_tokens=200)
    except ai_service.AIError as exc:
        raise AppError(503, "AI_UNAVAILABLE", f"AI 生成说明失败：{exc}") from exc

    # 只取第一行、去掉多余符号
    note = (text or "").strip().splitlines()[0].strip()
    note = note.strip("\"'“”‘’ ")
    return note[:200]


def apply_table_notes(
    objects: list[dict],
    question: str,
    notes: list[dict],
    limit: int = 25,
) -> list[dict]:
    """确定与问题关联的数据表。

    依据三样东西排序（顺序即权重）：
      ① 表名    —— 表名/表名的双字片段出现在问句里
      ② 说明    —— 用户写的说明里的词、或说明里提到的列名出现在问句里
      ③ 最近10条数据 —— 见 select_by_samples（需要连库，由调用方补分）

    **范围首先限制在「用户勾选的表」**：只要存在勾选/有说明的表，就只在这些表里挑，
    不再把全库的表补进来。没有标注的表不参与竞争——用户已经用勾选表达了意图。
    一张标注都没有时，才回退到按表名从全库挑（否则无表可用）。

    @param notes  [{table_name, pinned, note}]
    """
    marked: list[tuple[int, dict, str]] = []   # (基础分, 表, 说明)
    by_name = {_short_name(o.get("name") or ""): o for o in objects}
    q = (question or "").strip()

    seen_objs: set[int] = set()      # 同一条记录可能被存成两种名字，按对象去重
    for item in notes:
        name = _short_name(item.get("table_name") or "")
        obj = by_name.get(name)
        if not obj or id(obj) in seen_objs:
            continue      # 表已删除/改名，或已处理过
        seen_objs.add(id(obj))

        note = str(item.get("note") or "")
        score = 0
        # ① 表名出现在问句里
        base = _short_name(obj.get("name") or "").split(".")[-1]
        if base and base in q:
            score += 100
        else:
            bigrams = {base[i:i + 2] for i in range(len(base) - 1)} if base else set()
            score += sum(15 for bg in bigrams if bg in q)
        # ② 说明里的词 / 说明提到的列名出现在问句里
        if note and q:
            for token in _note_tokens(note):
                if token in q:
                    score += 30
            for col in obj.get("columns") or []:
                if col and str(col) in note and str(col) in q:
                    score += 15
        if item.get("pinned"):
            score += 10
        marked.append((score, obj, note))

    if not marked:
        # 一张标注都没有：退回全库按表名挑，保证有表可用
        return select_relevant(objects, question, limit)

    marked.sort(key=lambda x: -x[0])
    return [o for _s, o, _n in marked[:limit]]


def _note_tokens(note: str, min_len: int = 2) -> list[str]:
    """把说明切成可匹配的词：按标点/空白切分，取长度 >= min_len 的片段。"""
    raw = re.split(r"[\s,，。；;：:、/|()（）\[\]【】]+", note or "")
    return [t for t in raw if len(t) >= min_len]


FIX_PROMPT = """你写的 SQL 在数据库里执行失败了，请根据报错信息修正它。

规则：
1. 只输出修正后的**一条 SQL**，不要解释、不要 markdown 代码块；
2. 表名、列名必须来自下面给出的库结构，不能编造；
3. 常见错误与修法：
   - 「ORDER BY 列无效，未包含在聚合函数或 GROUP BY 中」
     → 聚合查询去掉 ORDER BY，或把该列加进 GROUP BY；
   - 「列名无效」→ 检查拼写，用库结构里真实存在的列；
   - 「语法错误」→ 检查是否少了逗号、括号、关键字；
   - 数据类型不匹配 → 文本值加引号、日期用合适的格式。
4. 如果原 SQL 思路本身不对（选错表/选错列），按用户需求重写。
"""


def fix_sql(
    config: dict | None,
    question: str,
    sql: str,
    error_message: str,
    objects: list[dict],
    notes: list[dict] | None = None,
) -> str:
    """执行失败后，把错误信息回传给模型让它重写一条 SQL。"""
    if not ai_service.is_enabled():
        raise AppError(400, "AI_DISABLED", "AI 功能已关闭")

    db_type = dialect.db_type_of(config)
    hint = DIALECT_HINTS.get(db_type, "")
    relevant = apply_table_notes(objects, question, notes or [])
    note_map = {
        _short_name(n.get("table_name") or ""): (n.get("note") or "").strip()
        for n in (notes or [])
        if (n.get("note") or "").strip()
    }

    user_prompt = (
        f"{_today_block()}\n\n"
        f"目标数据库方言：{hint}\n\n"
        f"可用的表与列：\n{build_schema_text(relevant, notes=note_map)}\n\n"
        f"用户需求：{question}\n\n"
        f"执行失败的 SQL：\n{sql}\n\n"
        f"数据库报错：{error_message}\n\n"
        "请输出修正后的 SQL。"
    )
    try:
        raw = ai_service.chat(FIX_PROMPT, user_prompt, temperature=0.0, max_tokens=800)
    except ai_service.AIError as exc:
        raise AppError(503, "AI_UNAVAILABLE", f"AI 修正失败：{exc}") from exc

    fixed = parse_sql_reply(raw)
    if not fixed:
        raise AppError(503, "AI_EMPTY", "AI 没有返回可用的修正 SQL")

    # 同样过一遍确定性修复
    try:
        from ..core import sqlview

        fixed, _ = sqlview.fix_illegal_order_by(fixed)
    except Exception:  # noqa: BLE001
        pass
    return fixed


def generate_cloud(
    config: dict | None,
    question: str,
    objects: list[dict],
    notes: list[dict] | None = None,
    hint_context: str = "",
    routines: list[dict] | None = None,
) -> dict:
    """用 DeepSeek 云端重新生成 SQL（本地模型拦下时的接管）。

    **直接复用本地那一轮的映射结果**（hint_context），不做任何重新准备：
    不建字典、不扫表、不重新匹配。「长征」在 仓库 列这个结论由千问那轮得出，
    云端拿来用即可——重算既慢，还可能得到和本地不一致的结果。
    """
    if not ai_service.cloud_enabled():
        raise AppError(400, "CLOUD_AI_DISABLED", "云端模型未配置密钥（环境变量 DC_CLOUD_AI_KEY）")

    question = (question or "").strip()
    if not question:
        raise AppError(400, "EMPTY_QUESTION", "请输入您想查询什么")

    db_type = dialect.db_type_of(config)
    if not objects:
        raise AppError(400, "NO_SCHEMA", "没有读取到库结构，无法生成 SQL")

    hint = DIALECT_HINTS.get(db_type, "")
    # 表清单：云端给宽一些（复杂查询常涉及多表关联）。
    # 这里只是按表名/说明打分排序，不查库，开销可忽略。
    relevant = apply_table_notes(objects, question, notes or [])[:25]
    note_map = {
        _short_name(n.get("table_name") or ""): (n.get("note") or "").strip()
        for n in (notes or [])
        if (n.get("note") or "").strip()
    }

    # **直接复用本地那一轮的映射结果**，云端不做任何重新准备：
    # 不建字典、不扫表、不重新匹配。本地千问已经查好在 仓库 列里，
    # 云端需要的只是这份结论，重算既慢又可能与本地不一致。
    hint_block = hint_context or ""

    user_prompt = (
        f"{_today_block()}\n\n"
        f"目标数据库方言：{hint}\n\n"
        f"可用的表与列（只能从这里选）：\n"
        f"{build_schema_text(relevant, notes=note_map, routines=routines)}\n\n"
        f"{hint_block}\n\n"
        f"用户需求：{question}\n\n"
        "请只输出一条可执行的 SQL 语句。"
    )

    # 云端是最后一道兜底，**不允许弃权**——所以把提示词里"可以弃权"那段去掉，
    # 否则它会跟着输出 `-- NEED_CLOUD`，用户就彻底拿不到结果了（实测踩过）。
    cloud_prompt = CLOUD_SYSTEM_PROMPT or SYSTEM_PROMPT
    try:
        raw = ai_service.chat_cloud(cloud_prompt, user_prompt, temperature=0.0, max_tokens=2000)
    except ai_service.AIError as exc:
        raise AppError(503, "AI_UNAVAILABLE", f"DeepSeek 生成失败：{exc}") from exc

    sql = parse_sql_reply(raw)
    if not sql:
        raise AppError(503, "AI_EMPTY", "DeepSeek 没有返回可用 SQL")

    # 兜底防止模型仍然吐弃权标记：云端弃权等于无解
    if is_decline(sql):
        raise AppError(
            503, "AI_EMPTY",
            "云端模型也没能生成可用的 SQL，请把需求拆成更小的查询",
        )

    try:
        from ..core import sqlview
        sql, _ = sqlview.fix_illegal_order_by(sql)
    except Exception:  # noqa: BLE001
        pass

    log.info("云端兜底生成完成：%s 字", len(sql))
    return {
        "success": True,
        "sql": sql,
        "raw": raw,
        "engine": "deepseek",
        "engine_label": ai_service.cloud_config()["model"],
    }


def generate(
    config: dict | None,
    question: str,
    objects: list[dict],
    notes: list[dict] | None = None,
    routines: list[dict] | None = None,
) -> dict:
    """把一句中文需求转成 SQL。只返回 SQL，不执行。

    notes：用户在表结构面板里勾选/写说明的表（[{table_name, pinned, note}]），
    用于优先挑选相关表。
    """
    question = (question or "").strip()
    if not question:
        raise AppError(400, "EMPTY_QUESTION", "请输入您想查询什么")

    if not ai_service.is_enabled():
        raise AppError(400, "AI_DISABLED", "AI 功能已关闭（环境变量 DC_AI_DISABLED）")

    db_type = dialect.db_type_of(config)
    if not objects:
        raise AppError(
            400,
            "NO_SCHEMA",
            "没有读取到库结构（库里没有表？），无法生成 SQL",
        )

    hint = DIALECT_HINTS.get(db_type, "")

    # ══════════════════════════════════════════════════════════════
    # 三步（按需求确定）：
    #   ① 确定与问题关联的数据表
    #      依据三项：**表名** + **补充说明** + **投递的最近 10 条数据**
    #   ② 上述范围**首先限定在「勾选的表」**里（没标注时才回退全库）
    #   ③ 关联表确认之后，**再对该表建字典**做值→列映射
    # 最后把 表结构 + 说明 + 值映射 一起投递给 AI。
    # ══════════════════════════════════════════════════════════════
    from . import value_dict

    # ① + ② 定表：先在勾选/有说明的表里按 表名 + 说明 排序
    candidates = apply_table_notes(objects, question, notes or [])

    # ① 的第三项依据：最近 10 条样例数据里出现的值，若命中问句则提升该表。
    # 只对候选表做（通常就是用户勾选的几张），代价可控。
    try:
        sample_scores = value_dict.score_by_samples(
            config, candidates[:PICK_MAX_TABLES], question, top=10, budget_seconds=3.0
        )
        if sample_scores:
            # 稳定排序：样例命中加分后重新排，未命中的保持原顺序
            base_order = {id(o): i for i, o in enumerate(candidates)}
            candidates = sorted(
                candidates,
                key=lambda o: (
                    -sample_scores.get(_short_name(o.get("name") or ""), 0),
                    base_order[id(o)],
                ),
            )
            log.info("样例行命中：%s", sample_scores)
    except Exception as exc:  # noqa: BLE001 - 样例打分失败不影响主流程
        log.info("样例打分跳过：%s", exc)

    # ③ 对关联表建字典：逐张尝试，**选命中用户词最多的那张**。
    #
    # 之前是"命中即停"，实测出过问题：第 1 张表碰巧命中一个无关词（如「某品牌」
    # 命中了「厂家简称」）就停下，而真正相关的表（含「同济」在仓库列）没被扫到，
    # 结果字典和最终 SQL 用的表不是同一张。
    # 现在改为比较前几张表的命中覆盖度，选最好的那张。
    best_obj: dict | None = None
    best_hits: list[dict] = []
    tried: list[str] = []
    for obj in candidates[:PICK_MAX_TABLES]:
        short = _short_name(obj.get("name") or "")
        tried.append(short)
        try:
            dictionary = value_dict.build_dictionary(
                config, [obj], budget_seconds=PICK_TABLE_SECONDS
            )
            hits = value_dict.match_terms(question, dictionary)
        except Exception as exc:  # noqa: BLE001 - 单表建字典失败就试下一张
            log.info("建字典失败（%s）：%s", short, exc)
            hits = []

        # 覆盖度 = 命中的不同用户词个数（同一词命中多列只算一次）
        covered = len({h["word"] for h in hits})
        if covered > len({h["word"] for h in best_hits}):
            best_obj, best_hits = obj, hits
        # 已经覆盖 2 个以上不同的词，基本可以确定是这张表了
        if covered >= 2:
            break

    if best_obj is not None and best_hits:
        chosen = [best_obj]
        mapped = best_hits
        log.info(
            "定表：%s（覆盖 %d 个词，%d 条映射；尝试过 %s）",
            _short_name(best_obj.get("name") or ""),
            len({h["word"] for h in best_hits}),
            len(best_hits),
            tried,
        )
    else:
        # 没有任何表能解释用户提到的值：用第一张候选表，不建映射
        chosen = candidates[:1]
        mapped = []
        log.info("无值映射命中，使用首个候选表；尝试过 %s", tried)

    relevant = chosen + [o for o in candidates if o not in chosen]
    hint_block = value_dict.format_hint(mapped) if mapped else ""

    # 表说明：{表短名: 说明}。**和映射关系一起提交给模型**——
    # 说明里写着业务约定（"销量默认指金额""发票金额大量重复不能汇总"），
    # 这是模型决定用哪个列做聚合的唯一依据，只拿来排序等于白写。
    # 函数/存储过程的说明单独挑出来：它们**不参与定表**（不能 FROM），
    # 只帮 AI 判断什么时候该调用这个例程。
    note_map = {
        _short_name(n.get("table_name") or ""): (n.get("note") or "").strip()
        for n in (notes or [])
        if (n.get("note") or "").strip() and n.get("object_kind", "table") != "routine"
    }
    routine_notes = {
        (n.get("table_name") or ""): (n.get("note") or "").strip()
        for n in (notes or [])
        if (n.get("note") or "").strip() and n.get("object_kind") == "routine"
    }
    pinned_routines = [
        (n.get("table_name") or "")
        for n in (notes or [])
        if n.get("pinned") and n.get("object_kind") == "routine"
    ]

    user_prompt = (
        f"{_today_block()}\n\n"
        f"目标数据库方言：{hint}\n\n"
        f"可用的表与列（只能从这里选）：\n"
        f"{build_schema_text(relevant, notes=note_map, routines=routines, routine_notes=routine_notes, pinned_routines=pinned_routines)}\n\n"
        f"{hint_block}\n\n"
        f"用户需求：{question}\n\n"
        "请只输出一条可执行的 SQL 语句。"
    )

    try:
        raw = ai_service.chat(SYSTEM_PROMPT, user_prompt, temperature=0.0, max_tokens=800)
    except ai_service.AIError as exc:
        raise AppError(503, "AI_UNAVAILABLE", f"AI 生成失败：{exc}") from exc

    sql = parse_sql_reply(raw)
    if not sql:
        raise AppError(503, "AI_EMPTY", "AI 没有返回可用 SQL，请换一种说法再试")

    # 本地模型主动弃权（多步查询没把握）→ 不返回 SQL，让前端直接转云端。
    # 宁可弃权，也不要让用户拿到一份"看着像样、口径算错"的结果。
    if is_decline(sql):
        log.info("本地千问弃权（多步查询），转云端处理")
        raise AppError(
            503,
            "NEED_CLOUD",
            "这个问题涉及多步查询，本地模型没有把握，正在转给云端模型处理",
            {"hint_block": hint_block},
        )

    # 第二道判断：**程序检查结构复杂度**，不依赖模型自觉。
    # 实测本地小模型经常"自以为能写"，交出一份语法能跑、数字全错的多步查询
    # （例如拿 `LEFT(月份,2)` 当关联键，去年与今年的月份永不相等，今年整列为 0）。
    # 这种错误跑起来不报错、结果也不为空，只能靠结构特征拦下。
    reasons = complexity_reasons(sql)
    if is_too_complex(sql):
        log.info("本地 SQL 结构过复杂（%s），转云端处理", "、".join(reasons))
        # 把本轮已经准备好的**原始资料**一起带出去，云端直接复用，
        # 不重新扫库——两边看到的信息一致，也省一次字典构建。
        raise AppError(
            503,
            "NEED_CLOUD",
            f"这个问题需要多步查询（{'、'.join(reasons)}），正在转给云端模型处理",
            {"hint_block": hint_block, "reasons": reasons},
        )

    # 确定性修复：模型常见的"聚合查询按未聚合列排序"必然报错，
    # 这里在返回前就改掉，用户根本看不到那条错误 SQL。
    fixed_note = ""
    try:
        from ..core import sqlview

        sql, fixed_note = sqlview.fix_illegal_order_by(sql)
        if fixed_note:
            log.info("自动修正 SQL：%s", fixed_note)
    except Exception as exc:  # noqa: BLE001 - 修正失败不影响返回
        log.info("自动修正跳过：%s", exc)
        fixed_note = ""

    log.info(
        "自然语言转 SQL 完成：%s 字 → %s 字，词汇映射命中 %d 条",
        len(question), len(sql), len(mapped),
    )
    return {
        "success": True,
        "sql": sql,
        "raw": raw,
        "db_type": db_type,
        "model_hint": hint,
        "auto_fix": fixed_note,
        # 哪个模型生成的：界面上要告诉用户（本地千问 vs 云端 DeepSeek）
        "engine": "local",
        "engine_label": ai_service.ai_config()["model"],
    }
