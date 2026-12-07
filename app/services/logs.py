"""日志查询：数据操作审计、配置变更、服务运行日志。

三类日志分标签、统一分页与筛选的页面布局（三类日志分标签、统一分页与筛选）。
"""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path

from ..config.settings import SETTINGS
from ..db import sqlite as sqlite_db

LOG_KINDS = ("data", "config", "runtime")

ACTION_LABELS = {
    "query": "查",
    "save": "存",
    "delete": "删",
}


def _paged(total: int, page: int, page_size: int, items: list[dict]) -> dict:
    page = max(1, int(page))
    page_size = min(max(1, int(page_size)), 500)
    pages = (total + page_size - 1) // page_size if total else 0
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": pages,
    }


# ---------------------------------------------------------------- 数据操作日志


def query_data_audit(
    *,
    entity: str | None = None,
    action: str | None = None,
    success: bool | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    keyword: str | None = None,
    page: int = 1,
    page_size: int = 50,
) -> dict:
    """查询 data_audit 表（查/存/删的调用记录）。"""
    where = " WHERE 1 = 1"
    params: list = []
    if entity:
        where += " AND entity = ?"
        params.append(entity.strip())
    if action:
        where += " AND action = ?"
        params.append(action.strip())
    if success is not None:
        where += " AND success = ?"
        params.append(1 if success else 0)
    if date_from:
        where += " AND ts >= ?"
        params.append(date_from.strip())
    if date_to:
        where += " AND substr(ts, 1, 10) <= ?"
        params.append(date_to.strip())
    if keyword:
        kw = f"%{keyword.strip()}%"
        where += " AND (entity LIKE ? OR key_value LIKE ? OR changes LIKE ? OR error LIKE ?)"
        params.extend([kw, kw, kw, kw])

    conn = sqlite_db.get_conn()
    total = conn.execute(f"SELECT COUNT(*) FROM data_audit{where}", params).fetchone()[0]
    page = max(1, int(page))
    page_size = min(max(1, int(page_size)), 500)
    offset = (page - 1) * page_size
    rows = conn.execute(
        f"SELECT * FROM data_audit{where} ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?",
        [*params, page_size, offset],
    ).fetchall()
    items = []
    for row in rows:
        item = dict(row)
        item["action_label"] = ACTION_LABELS.get(item["action"], item["action"])
        item["success"] = bool(item["success"])
        items.append(item)
    return _paged(total, page, page_size, items)


def data_audit_entities() -> list[str]:
    rows = sqlite_db.get_conn().execute(
        "SELECT DISTINCT entity FROM data_audit ORDER BY entity"
    ).fetchall()
    return [r[0] for r in rows]


# ---------------------------------------------------------------- 配置变更


def query_config_changes(
    *,
    entity: str | None = None,
    action: str | None = None,
    keyword: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    page: int = 1,
    page_size: int = 50,
) -> dict:
    """配置变更记录。

    数据表接口配置的增删改都写 meta 表不现实，这里改为从
    data_entity 的 created_at / updated_at 推导「当前状态」，
    并对最近的配置操作给出可读摘要。
    """
    conn = sqlite_db.get_conn()
    where = " WHERE 1 = 1"
    params: list = []
    if entity:
        where += " AND name = ?"
        params.append(entity.strip())
    if date_from:
        where += " AND substr(updated_at, 1, 10) >= ?"
        params.append(date_from.strip())
    if date_to:
        where += " AND substr(updated_at, 1, 10) <= ?"
        params.append(date_to.strip())
    if keyword:
        kw = f"%{keyword.strip()}%"
        where += " AND (name LIKE ? OR module LIKE ? OR project LIKE ? OR physical_object LIKE ?)"
        params.extend([kw, kw, kw, kw])

    total = conn.execute(
        f"SELECT COUNT(*) FROM data_entity{where}", params
    ).fetchone()[0]
    page = max(1, int(page))
    page_size = min(max(1, int(page_size)), 500)
    rows = conn.execute(
        f"SELECT * FROM data_entity{where} ORDER BY updated_at DESC LIMIT ? OFFSET ?",
        [*params, page_size, (page - 1) * page_size],
    ).fetchall()

    items = []
    for row in rows:
        item = dict(row)
        created = (item.get("created_at") or "")[:19]
        updated = (item.get("updated_at") or "")[:19]
        item["change_type"] = "新增" if created and created == updated else "修改"
        item["action_label"] = item["change_type"]
        items.append(item)

    if action:
        items = [i for i in items if i["change_type"] == action]

    return _paged(total, page, page_size, items)


# ---------------------------------------------------------------- 服务运行日志


def _read_tail(path: Path, max_lines: int) -> list[str]:
    if not path.exists():
        return []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    lines = text.splitlines()
    return lines[-max_lines:] if len(lines) > max_lines else lines


def query_runtime(
    *,
    source: str = "out",
    keyword: str | None = None,
    max_lines: int = 2000,
    page: int = 1,
    page_size: int = 100,
) -> dict:
    """服务运行日志（读取 logs/ 下的日志文件尾部）。"""
    names = {"out": "datacentor.out.log", "err": "datacentor.err.log"}
    path = SETTINGS.log_dir / names.get(source, names["out"])
    lines = _read_tail(path, max_lines)
    if keyword:
        kw = keyword.strip().lower()
        lines = [ln for ln in lines if kw in ln.lower()]
    lines.reverse()  # 最新的在前

    total = len(lines)
    page = max(1, int(page))
    page_size = min(max(1, int(page_size)), 500)
    start = (page - 1) * page_size
    chunk = lines[start : start + page_size]
    items = [{"line_no": total - start - i, "text": ln} for i, ln in enumerate(chunk)]
    return _paged(total, page, page_size, items)


# ---------------------------------------------------------------- 导出


def to_csv(kind: str, rows: list[dict]) -> bytes:
    """导出 CSV（UTF-8 BOM，Excel 可直接打开）。"""
    buf = io.StringIO()
    if kind == "runtime":
        buf.write("序号,内容\n")
        for r in rows:
            buf.write(f'{r.get("line_no","")},"{str(r.get("text","")).replace(chr(34), chr(34)*2)}"\n')
    elif kind == "config":
        writer = csv.writer(buf)
        writer.writerow(["类型", "接口名称", "项目", "业务区块", "数据表", "连接", "创建时间", "更新时间"])
        for r in rows:
            writer.writerow([
                r.get("change_type", ""), r.get("name", ""), r.get("project", ""),
                r.get("module", ""), r.get("physical_object", ""),
                r.get("connection_name", ""), r.get("created_at", ""), r.get("updated_at", ""),
            ])
    else:
        writer = csv.writer(buf)
        writer.writerow(["时间", "接口", "动作", "工作原语", "主键", "变更", "来源", "结果", "错误"])
        for r in rows:
            writer.writerow([
                r.get("ts", ""), r.get("entity", ""), r.get("action_label", r.get("action", "")),
                r.get("primitive", "") or "", r.get("key_value", "") or "",
                r.get("changes", "") or "", r.get("source", "") or "",
                "成功" if r.get("success") else "失败", r.get("error", "") or "",
            ])
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def export_rows(kind: str, **filters) -> list[dict]:
    """导出用：不分页，最多取 5000 条。"""
    filters.pop("page", None)
    filters.pop("page_size", None)
    if kind == "runtime":
        return query_runtime(max_lines=10000, page=1, page_size=10000, **filters)["items"]
    if kind == "config":
        return query_config_changes(page=1, page_size=5000, **filters)["items"]
    return query_data_audit(page=1, page_size=5000, **filters)["items"]
