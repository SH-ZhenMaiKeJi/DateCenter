"""项目服务：新建、改名、接口前缀规则。

层级关系：
    项目（project）
      └ 业务区块（module）—— 由用户在接口配置里维护
          └ 接口（name）

命名规则：接口名 = 「项目名_接口名」。
- 保存时若接口名不以「项目名_」开头，自动补上；
- 已经以该前缀开头的，不重复添加；
- 项目改名时，把该项目下所有接口名的开头前缀批量替换为新项目名。

改名安全约定（来自使用方确认）：
- 只替换**开头那一个**前缀，「付款申请_付款申请_副本」→「付款管理_付款申请_副本」；
- 任何一条改名后撞上已有接口名，**整批拒绝**，一个都不改，并列出冲突。
"""

from __future__ import annotations

import logging

from ..db import sqlite as sqlite_db
from ..errors import AppError

log = logging.getLogger("datacentor.project")

UNCATEGORIZED = "未分类"
SEP = "_"


def with_project_prefix(project: str, name: str) -> str:
    """给接口名加上项目前缀；已有则不加。

    「未分类」是兜底项目，不加前缀——它不是一个真实业务项目，
    加上会得到「未分类_xxx」这种没有意义的名称。
    """
    project = (project or "").strip()
    name = (name or "").strip()
    if not project or not name or project == UNCATEGORIZED:
        return name
    prefix = project + SEP
    if name.startswith(prefix):
        return name
    return prefix + name


def strip_project_prefix(project: str, name: str) -> str:
    """去掉开头的项目前缀，得到「接口本名」。"""
    prefix = (project or "").strip() + SEP
    if prefix and prefix != SEP and name.startswith(prefix):
        return name[len(prefix) :]
    return name


def replace_project_prefix(old_project: str, new_project: str, name: str) -> str:
    """把接口名开头的旧项目前缀替换为新项目前缀。

    只动开头那一个，中间出现的相同文字不受影响。
    没有前缀时，按新项目补上。
    """
    old_prefix = (old_project or "").strip() + SEP
    new_prefix = (new_project or "").strip() + SEP
    if name.startswith(old_prefix):
        return new_prefix + name[len(old_prefix) :]
    return new_prefix + name


def list_projects() -> list[dict]:
    return sqlite_db.list_projects()


def create_project(name: str) -> dict:
    name = (name or "").strip()
    if not name:
        raise AppError(400, "BAD_PROJECT_NAME", "项目名不能为空")
    if SEP in name:
        # 下划线是接口名的分隔符，项目名里出现会让前缀解析产生歧义
        raise AppError(
            400,
            "BAD_PROJECT_NAME",
            f"项目名不能包含下划线「{SEP}」——它是接口名「项目_接口」的分隔符",
        )
    if sqlite_db.project_exists(name):
        raise AppError(400, "PROJECT_EXISTS", f"项目「{name}」已存在")
    sqlite_db.add_empty_project(name)
    return {"success": True, "name": name, "message": f"已创建项目「{name}」"}


def rename_project(old: str, new: str, reload_probe=None) -> dict:
    """项目改名，并批量替换其下所有接口名的前缀。

    先整体计算新名称并检查冲突，全部通过后才落库——
    任何一条冲突都整批拒绝，避免出现「改了一半」的状态。

    落库时会**同时**改接口名的前缀和 project 字段（同一事务），
    否则新项目标签下会因为 project 还是旧名而查不到这些接口。

    reload_probe：传入后会重载配置缓存（API 层传 inspect_mod.probe_entity）。
    改名必须重载缓存，否则 /entity/list 读到的仍是旧快照，
    前端按新项目名过滤会一条都看不到。
    """
    old = (old or "").strip()
    new = (new or "").strip()

    if not new:
        raise AppError(400, "BAD_PROJECT_NAME", "新项目名不能为空")
    if SEP in new:
        raise AppError(
            400,
            "BAD_PROJECT_NAME",
            f"项目名不能包含下划线「{SEP}」——它是接口名「项目_接口」的分隔符",
        )
    if old == new:
        return {"success": True, "changed": 0, "message": "项目名未变化"}
    if not sqlite_db.project_exists(old):
        raise AppError(404, "PROJECT_NOT_FOUND", f"项目「{old}」不存在")
    if sqlite_db.project_exists(new):
        raise AppError(400, "PROJECT_EXISTS", f"项目「{new}」已存在")

    rows = sqlite_db.entities_in_project(old)

    # 1) 计算所有接口的新名称
    planned: list[tuple[str, str]] = []
    for row in rows:
        old_name = row["name"]
        new_name = replace_project_prefix(old, new, old_name)
        planned.append((old_name, new_name))

    # 2) 冲突检查：新名称不能与「其它项目」的接口重名，
    #    也不能在同一批内部互相撞名
    all_names = {r["name"] for r in sqlite_db.list_entities()}
    moving = {old_name for old_name, _ in planned}
    conflicts: list[dict] = []
    seen: dict[str, str] = {}
    for old_name, new_name in planned:
        if new_name in all_names and new_name not in moving:
            conflicts.append({"from": old_name, "to": new_name, "reason": "已存在同名接口"})
        if new_name in seen:
            conflicts.append(
                {
                    "from": old_name,
                    "to": new_name,
                    "reason": f"与本项目的「{seen[new_name]}」改名后重名",
                }
            )
        seen[new_name] = old_name

    if conflicts:
        raise AppError(
            409,
            "RENAME_CONFLICT",
            f"改名后有 {len(conflicts)} 个接口名冲突，整批未改动",
            {"conflicts": conflicts},
        )

    # 3) 落库：接口名与所属项目在同一个事务里切换，不会出现半截状态
    changed = sqlite_db.rename_project_entities(old, new, planned)
    sqlite_db.rename_empty_project(old, new)

    # 4) 重载配置缓存：内存快照不重载，新项目标签下就查不到这些接口
    if reload_probe is not None:
        from ..core.config_store import STORE

        STORE.reload(connection_probe=reload_probe)

    log.info("项目「%s」改名为「%s」，同步更新 %d 个接口名", old, new, len(planned))
    return {
        "success": True,
        "changed": changed,
        "renamed": [{"from": a, "to": b} for a, b in planned],
        "message": f"项目已改名为「{new}」，同步更新 {len(planned)} 个接口名称",
    }


def move_entities(
    names: list[str], target_project: str, reload_probe=None
) -> dict:
    """把一批接口迁移到另一个项目，并**同步改写接口名前缀**。

    命名规则：接口名 = 「项目名_接口名」。迁移到新项目后：
    - 去掉原项目的开头前缀，再补上目标项目的前缀；
    - 「未分类」是兜底项目，迁入/迁出时都不加/去掉前缀。

    安全约定与项目改名一致：
    - 只动开头那一个前缀，中间出现的相同文字不受影响；
    - 任何一条迁移后撞名，**整批拒绝**，一个都不改，并列出冲突。

    reload_probe：传入后重载配置缓存，保证页面立刻能看到迁移结果。
    """
    target = (target_project or "").strip()
    if not target:
        raise AppError(400, "BAD_PROJECT_NAME", "目标项目不能为空")
    if SEP in target:
        raise AppError(
            400,
            "BAD_PROJECT_NAME",
            f"项目名不能包含下划线「{SEP}」——它是接口名「项目_接口」的分隔符",
        )
    if not sqlite_db.project_exists(target) and target != UNCATEGORIZED:
        # 「未分类」是兜底项目，库里不一定有登记，但永远可以作为迁移目标
        raise AppError(404, "PROJECT_NOT_FOUND", f"项目「{target}」不存在")

    # 去重并校验存在性
    wanted = [n for n in dict.fromkeys(n.strip() for n in names) if n]
    if not wanted:
        raise AppError(400, "EMPTY_SELECTION", "请至少选择一个数据接口")

    rows = {row["name"]: row for row in sqlite_db.list_entities()}
    missing = [n for n in wanted if n not in rows]
    if missing:
        raise AppError(
            404, "ENTITY_NOT_FOUND", f"接口不存在：{', '.join(missing)}", {"missing": missing}
        )

    # 1) 计算迁移后的新名称
    planned: list[tuple[str, str]] = []
    for name in wanted:
        source = (rows[name].get("project") or UNCATEGORIZED).strip() or UNCATEGORIZED
        if source == target:
            # 已在目标项目下：只需挪动 project 字段，名称不变
            planned.append((name, name))
            continue
        # 先摘掉原项目前缀，再补目标项目前缀
        bare = strip_project_prefix(source, name)
        planned.append((name, with_project_prefix(target, bare)))

    # 2) 冲突检查：新名不能与「本次不迁移」的接口重名，也不能内部互撞
    all_names = set(rows)
    moving = {old for old, _ in planned}
    conflicts: list[dict] = []
    seen: dict[str, str] = {}
    for old_name, new_name in planned:
        if new_name != old_name and new_name in all_names and new_name not in moving:
            conflicts.append({"from": old_name, "to": new_name, "reason": "已存在同名接口"})
        if new_name in seen:
            conflicts.append(
                {
                    "from": old_name,
                    "to": new_name,
                    "reason": f"与本批次的「{seen[new_name]}」迁移后重名",
                }
            )
        seen[new_name] = old_name

    if conflicts:
        raise AppError(
            409,
            "MOVE_CONFLICT",
            f"迁移后有 {len(conflicts)} 个接口名冲突，整批未改动",
            {"conflicts": conflicts, "target": target},
        )

    # 3) 落库（名称 + project 同一事务）
    moved = sqlite_db.move_entities_to_project(target, planned)

    # 4) 登记目标项目；源项目若已空则继续保留（用户可能还要往回拖）
    if target != UNCATEGORIZED:
        sqlite_db.add_empty_project(target)

    if reload_probe is not None:
        from ..core.config_store import STORE

        STORE.reload(connection_probe=reload_probe)

    renamed = [{"from": a, "to": b} for a, b in planned if a != b]
    log.info("迁移 %d 个接口到项目「%s」", moved, target)
    return {
        "success": True,
        "moved": moved,
        "target": target,
        "renamed": renamed,
        "message": (
            f"已将 {moved} 个接口迁移到项目「{target}」"
            + (f"，同步更新 {len(renamed)} 个接口名" if renamed else "")
        ),
    }


def copy_entities_to_project(
    names: list[str], target_project: str, reload_probe=None
) -> dict:
    """把一批接口**复制**到另一个项目，原接口保持不变。

    与 move_entities 的区别：
    - 移动：原接口改名并换项目；
    - 复制：**新增**一份带目标项目前缀的接口，原接口一行不动。

    典型用途：建一个镜像项目用于调试（如 erp_debug），
    前端只改 DCLinkor.projectName 就能在两套接口之间切换。

    冲突规则与移动一致：任一目标名已存在则整批拒绝。
    """
    target = (target_project or "").strip()
    if not target:
        raise AppError(400, "BAD_PROJECT_NAME", "目标项目不能为空")
    if SEP in target:
        raise AppError(
            400,
            "BAD_PROJECT_NAME",
            f"项目名不能包含下划线「{SEP}」——它是接口名「项目_接口」的分隔符",
        )
    if not sqlite_db.project_exists(target) and target != UNCATEGORIZED:
        raise AppError(404, "PROJECT_NOT_FOUND", f"项目「{target}」不存在")

    wanted = [n for n in dict.fromkeys(n.strip() for n in names) if n]
    if not wanted:
        raise AppError(400, "EMPTY_SELECTION", "请至少选择一个数据接口")

    rows = {row["name"]: row for row in sqlite_db.list_entities()}
    missing = [n for n in wanted if n not in rows]
    if missing:
        raise AppError(
            404, "ENTITY_NOT_FOUND", f"接口不存在：{', '.join(missing)}", {"missing": missing}
        )

    # 1) 计算副本名称
    planned: list[tuple[str, str]] = []
    for name in wanted:
        source = (rows[name].get("project") or UNCATEGORIZED).strip() or UNCATEGORIZED
        bare = strip_project_prefix(source, name)
        planned.append((name, with_project_prefix(target, bare)))

    # 2) 冲突检查：副本名不能与任何已有接口重名（源接口本身也会重名，需排除「不复制」的情况）
    all_names = set(rows)
    conflicts: list[dict] = []
    seen: dict[str, str] = {}
    for old_name, new_name in planned:
        if new_name == old_name:
            conflicts.append(
                {"from": old_name, "to": new_name, "reason": "副本名与原接口相同，请换一个项目"}
            )
        elif new_name in all_names:
            conflicts.append({"from": old_name, "to": new_name, "reason": "已存在同名接口"})
        if new_name in seen:
            conflicts.append(
                {
                    "from": old_name,
                    "to": new_name,
                    "reason": f"与本批次的「{seen[new_name]}」副本重名",
                }
            )
        seen[new_name] = old_name

    if conflicts:
        raise AppError(
            409,
            "COPY_CONFLICT",
            f"复制后有 {len(conflicts)} 个接口名冲突，整批未改动",
            {"conflicts": conflicts, "target": target},
        )

    # 3) 落库：逐条按原配置复制，只改 name / project
    created = 0
    for old_name, new_name in planned:
        payload = {
            k: v
            for k, v in rows[old_name].items()
            if k not in ("id", "created_at", "updated_at")
        }
        payload["name"] = new_name
        payload["project"] = target
        sqlite_db.upsert_entity(payload)
        created += 1

    # 4) 登记目标项目
    if target != UNCATEGORIZED:
        sqlite_db.add_empty_project(target)

    if reload_probe is not None:
        from ..core.config_store import STORE

        STORE.reload(connection_probe=reload_probe)

    log.info("复制 %d 个接口到项目「%s」", created, target)
    return {
        "success": True,
        "copied": created,
        "target": target,
        "created": [{"from": a, "to": b} for a, b in planned],
        "message": f"已复制 {created} 个接口到项目「{target}」，原接口保持不变",
    }


def delete_project(name: str) -> dict:
    """删除项目：仅当下面没有接口时允许。"""
    name = (name or "").strip()
    if not sqlite_db.project_exists(name):
        raise AppError(404, "PROJECT_NOT_FOUND", f"项目「{name}」不存在")
    count = sqlite_db.count_project_entities(name)
    if count:
        raise AppError(
            400,
            "PROJECT_NOT_EMPTY",
            f"项目「{name}」下还有 {count} 个接口，请先移走或删除",
        )
    sqlite_db.remove_empty_project(name)
    return {"success": True, "message": f"已删除项目「{name}」"}
