"""列数据字典：用库里的真实值帮助 AI 把用户的词对到列上。

背景：用户说「甲公司」时，AI 只能猜列名，容易写出 `公司名称 like '%甲工司%'`
这种拼错的值。这里直接对相关表做 GROUP BY，拿到真实存在的值，
再把「用户提到的词 → 出现在哪张表哪一列」告诉 AI。

设计取舍：
- **不预建全库字典**：只为当次已确定的相关表建；
- **每次现算**：不做缓存，保证数据永远是最新的；
- **按数据类型筛列**：只取文本型字段。数值/日期/二进制/blob/图片等列
  用户不会"说出"它们的值（没人会问「帮我查 1835.00 的记录」），建了没用；
- **静默降级**：字典只是增强，建失败/超时都不能挡住 AI 生成；
- **只读**：永远走只读连接，不碰「允许执行 SQL」授权。
"""

from __future__ import annotations

import logging
import time
from typing import Any

from ..db import connection as DB
from ..db import dialect

log = logging.getLogger("datacentor.value_dict")

# ---- 建字典的规模控制 ----
MAX_VALUES_PER_COLUMN = 500   # 每列最多取多少个不同值
MAX_VALUE_LEN = 200           # 太长的值不放进字典（多半是备注/正文）
TOTAL_BUDGET_SECONDS = 6.0    # 整体时间预算，超了就带着已有结果返回

# 文本型字段的类型名（小写、前缀匹配）。
# 只对这些类型建字典：用户可能把它们的值说出口（公司名、医院名、状态…）。
_TEXT_TYPE_PREFIXES = (
    "char", "varchar", "nvarchar", "nchar", "text", "ntext",
    "string", "enum", "set", "json", "xml", "clob", "citext",
    "character",
)


def _is_text_column(col_type: str) -> bool:
    """该列是否文本型（值得建字典）。

    数值、日期、二进制、blob、image、bit 等一律排除——
    它们的值不会出现在用户的自然语言里。

    认不出类型时（空值）保守地当作文本：宁可多扫一列，
    也不要漏掉真正有用的维度列。
    """
    t = str(col_type or "").strip().lower()
    if not t:
        return True
    # 去掉长度/精度修饰：(255) / (10,2) / [] 之类
    for sep in ("(", "["):
        if sep in t:
            t = t.split(sep)[0]
    t = t.strip()
    return any(t.startswith(pfx) for pfx in _TEXT_TYPE_PREFIXES)


def _short_name(raw: str) -> str:
    """`库.表` → `表`；`库.schema.表` → `表`（与 nl2sql 保持一致）。"""
    text = str(raw or "")
    if "." not in text:
        return text
    parts = [p for p in text.split(".") if p]
    return parts[-1] if parts else text


def _quote(col: str, db_type: str) -> str:
    return dialect.quote_ident(dialect.claim_ident(col), db_type)


def _quote_table(name: str, db_type: str) -> str:
    return dialect.quote_object(name, db_type)


def _column_values(
    conn, table: str, column: str, db_type: str, limit: int
) -> list[tuple[str, int]]:
    """取该列的值：[(值, 出现次数)]，按频次倒序。

    **不加 `HAVING COUNT(*) > 1`**：那个条件会把「只出现过一次但真实存在」的值
    排除掉（例如某个网点只开过 1 张票），而用户完全可能刚好问它。
    字典的职责是"如实反映库里有什么"，不是"只保留常见值"。

    列的取舍交给**数据类型**（见 _is_text_column）：数值/日期/二进制列根本不扫。
    剩下来的文本列，再用 `TOP limit+1` 限制返回量：取回超过 limit 行说明
    这列基数过大（如发票号每行都不同），直接放弃这一列。
    """
    col = _quote(column, db_type)
    table_sql = _quote_table(table, db_type)
    probe = limit + 1

    if db_type == dialect.SQLSERVER:
        sql = (
            f"SELECT TOP {probe} {col} AS v, COUNT(*) AS n FROM {table_sql} "
            f"WHERE {col} IS NOT NULL AND {col} <> '' "
            f"GROUP BY {col} ORDER BY COUNT(*) DESC"
        )
    else:
        sql = (
            f"SELECT {col} AS v, COUNT(*) AS n FROM {table_sql} "
            f"WHERE {col} IS NOT NULL AND {col} <> '' "
            f"GROUP BY {col} ORDER BY COUNT(*) DESC LIMIT {probe}"
        )

    cursor = conn.cursor()
    cursor.execute(DB.sql_text(sql, db_type), [])
    rows = cursor.fetchall()

    # 取回超过上限 → 该列基数过大（如发票号、UUID），不建字典
    if len(rows) > limit:
        return []

    out: list[tuple[str, int]] = []
    for row in rows:
        value, freq = row[0], row[1]
        text = str(value).strip()
        if not text or len(text) > MAX_VALUE_LEN:
            continue
        out.append((text, int(freq or 0)))
    return out


def build_dictionary(
    config: dict | None,
    objects: list[dict],
    budget_seconds: float = TOTAL_BUDGET_SECONDS,
) -> dict[str, list[tuple[str, int]]]:
    """为给定表建列数据字典。

    @param objects  表列表（来自 catalog），已由调用方按价值排序
    @return { "表名.列名": [(值, 频次), ...] }

    任何异常都只记日志并返回已拿到的部分——字典是增强项，不能挡住主流程。
    """
    if not config or not objects:
        return {}

    db_type = dialect.db_type_of(config)
    dictionary: dict[str, list[tuple[str, int]]] = {}
    started = time.monotonic()
    scanned = 0

    for obj in objects:
        if time.monotonic() - started > budget_seconds:
            log.info("建字典超出时间预算，已停止（已采集 %d 列）", len(dictionary))
            break

        raw_name = obj.get("name") or ""
        table = raw_name  # 用带库名的全名查，避免默认 schema 不匹配
        short = _short_name(raw_name)
        types = obj.get("column_types") or {}
        # 只扫文本型字段：数值/日期/二进制/image 等列的值不会出现在用户的话里
        candidates = [
            c for c in (obj.get("columns") or [])
            if c and _is_text_column(types.get(c, ""))
        ]
        if not candidates:
            continue

        # 整张表复用同一个连接：逐列开关连接在几百张表上会慢一个数量级
        try:
            with DB.connection_scope(config) as conn:
                for column in candidates:
                    if time.monotonic() - started > budget_seconds:
                        break
                    try:
                        values = _column_values(
                            conn, table, column, db_type, MAX_VALUES_PER_COLUMN
                        )
                        if values:
                            dictionary[f"{short}.{column}"] = values
                    except Exception as exc:  # noqa: BLE001 - 单列失败不影响其它列
                        log.debug("建字典失败：%s.%s → %s", short, column, exc)
                        continue
            scanned += 1
        except Exception as exc:  # noqa: BLE001 - 单表失败不影响其它表
            log.debug("建字典跳过表：%s → %s", short, exc)
            continue

    log.info(
        "列字典完成：扫描 %d/%d 张表、%d 列、耗时 %.1fs",
        scanned,
        len(objects),
        len(dictionary),
        time.monotonic() - started,
    )
    return dictionary


def score_by_samples(
    config: dict | None,
    objects: list[dict],
    question: str,
    top: int = 10,
    budget_seconds: float = 3.0,
) -> dict[str, int]:
    """按「最近 N 条样例数据」给每张表打分。

    定表依据的第三项：表名和说明是"人写的描述"，样例数据是"表里真装的东西"。
    问句里提到的词如果出现在某张表的样例行里，这张表就更可能相关。

    @return {表短名: 分数}。取不到数据的表不出现在结果里（按 0 分看待）。
    """
    if not config or not objects:
        return {}

    from ..admin import inspect as inspect_mod   # 延迟导入，避免循环依赖

    q = (question or "").strip()
    if not q:
        return {}

    scores: dict[str, int] = {}
    started = time.monotonic()
    for obj in objects:
        if time.monotonic() - started > budget_seconds:
            log.info("样例打分超时，已评估 %d 张表", len(scores))
            break
        raw = obj.get("name") or ""
        short = _short_name(raw)
        try:
            info = inspect_mod.inspect_object(config, raw, top=top)
        except Exception as exc:  # noqa: BLE001 - 单表取样失败不影响其它表
            log.debug("样例打分跳过 %s：%s", short, exc)
            continue

        score = 0
        seen: set[str] = set()
        for row in info.get("sample") or []:
            for value in (row or {}).values():
                if value is None:
                    continue
                text = str(value).strip()
                if not text or len(text) > MAX_VALUE_LEN or text in seen:
                    continue
                seen.add(text)
                # 样例值出现在问句里 → 强相关（用户说的很可能就是它）
                if len(text) >= 2 and text in q:
                    score += 40
        if score:
            scores[short] = score
    return scores


def match_terms(
    question: str,
    dictionary: dict[str, list[tuple[str, int]]],
    max_hits: int = 40,
) -> list[dict]:
    """把用户输入里提到的「真实数据值」找出来。

    规则（需求确认）：字典值包含在用户输入里即命中，不做模糊相似度，
    避免「甲公司」把「甲工司」也匹配上这种误判。

    @return [{word, table, column, value, freq}]，按频次倒序
    """
    text = str(question or "")
    if not text.strip() or not dictionary:
        return []
    lowered = text.lower()

    hits: list[dict] = []
    for key, values in dictionary.items():
        table, _, column = key.partition(".")
        for value, freq in values:
            if not value:
                continue
            # 太短的值（如单字"货"）容易随机命中，要求至少 2 个字符
            if len(value) < 2:
                continue
            if value.lower() in lowered:
                hits.append(
                    {
                        "word": value,
                        "table": table,
                        "column": column,
                        "value": value,
                        "freq": freq,
                    }
                )

    # 频次高的优先；同样长时更长的值更具体
    hits.sort(key=lambda h: (-h["freq"], -len(h["word"])))
    return hits[:max_hits]


def format_hint(hits: list[dict]) -> str:
    """把命中结果整理成提示词片段。

    同一个词命中多列时**全部列出**，由 AI 结合上下文选择
    （需求确认：不做程序化取舍）。
    """
    if not hits:
        return ""

    grouped: dict[str, list[dict]] = {}
    for hit in hits:
        grouped.setdefault(hit["word"], []).append(hit)

    lines = ["## 用户在需求中提到的具体数据值（已在本库核实）"]
    for word, items in grouped.items():
        lines.append(f"- 「{word}」出现在：")
        for it in items:
            lines.append(
                f"  · 表 {it['table']} 的列 {it['column']}"
                f"（该值约有 {it['freq']} 条记录）"
            )
    lines.append("")
    lines.append("写 SQL 时请遵守（**这些是实测过的硬约束**）：")
    lines.append("1. 用上面列出的「列」写这个值，**不要换用其它列**——")
    lines.append("   其它列里可能根本没有这个值（例如「部门」列存的是公司名，不是网点名）。")
    lines.append("2. 值的写法必须与上面完全一致（含空格、标点、繁简）。")
    lines.append("3. 同一个词出现在多列时，优先选**更具体**的那一列")
    lines.append("   （值在两个列里都能匹配时，选语义更贴合用户描述的那个）。")
    lines.append("4. 表说明里对列的描述如果和这里冲突，**以这里为准**——")
    lines.append("   这里是查库得到的真实取值，说明是人工写的概述。")
    lines.append("5. 未在上表中出现的值，不要臆造字面量。")
    return "\n".join(lines)
