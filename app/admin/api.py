"""管理接口 /admin/api/*（设计方案 9.5）。

这些接口与业务数据接口 /api 分开路由，但同样不做权限——
隔离靠网络层（内网 + 反向代理），见设计方案 1.5。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime

from fastapi import APIRouter, File, Form, Request, UploadFile

from ..config.crypto import encrypt_password
from ..config.settings import SETTINGS
from ..core import validator
from ..core.config_store import STORE
from ..core.entity import Entity
from ..db import connection as DB
from ..db import dialect
from ..db import sqlite_file
from ..db import sqlite as sqlite_db
from ..errors import AppError
from ..schemas import (
    ConnectionCheckRequest,
    ConnectionRequest,
    EntityRequest,
)
from . import conncheck
from . import inspect as inspect_mod

log = logging.getLogger("datacentor.admin")

router = APIRouter(prefix="/admin/api", tags=["管理"])


def _audit_source(request: Request) -> str:
    ip = request.client.host if request.client else ""
    ua = request.headers.get("user-agent", "")
    return f"{ip} | {ua}"[:400]


def _public_connection(row: dict) -> dict:
    """给页面看的连接对象：去掉密文，补上文件库的路径信息。"""
    item = dict(row)
    item.pop("password_enc", None)
    item["has_password"] = bool(row.get("password_enc"))
    item.update(DB.connection_summary(row))
    return item


def _normalize_connection_type(payload: ConnectionRequest) -> str:
    db_type = (payload.db_type or dialect.SQLSERVER).strip().lower()
    if db_type not in dialect.DB_TYPES:
        raise AppError(
            400,
            "BAD_DB_TYPE",
            f"不支持的数据库类型「{payload.db_type}」，可用：{'、'.join(dialect.DB_TYPES)}",
        )
    return db_type


# ---------------------------------------------------------------- 连接


@router.get("/connection", summary="读取默认连接配置（不含密码，兼容旧调用）")
def get_connection() -> dict:
    """兼容旧调用：返回当前默认连接。

    注意不能用硬编码的 "default"：连接可以随便改名（现在默认叫「测试连接」）。
    """
    name = sqlite_db.resolve_default_connection_name()
    row = sqlite_db.get_connection(name) if name else None
    if not row:
        return {"success": True, "connection": None}
    return {"success": True, "connection": _public_connection(row)}


@router.get("/connection-default", summary="当前默认连接")
def get_default_connection() -> dict:
    """放在 /connection-default，不用 /connection/default。

    因为连接名可能是任意字符串（历史数据里就有叫 "default" 的连接），
    /connection/{name} 会把 /connection/default 抢走，导致读取名叫 default
    的连接时反而返回「当前默认连接」，前端拿到没有 connection 字段的响应。
    """
    name = sqlite_db.resolve_default_connection_name()
    explicit = sqlite_db.get_default_connection_name()
    return {
        "success": True,
        "name": name,
        "explicit": explicit is not None,   # 是否被显式指定过
    }


@router.post("/connection-set-default", summary="指定默认连接")
def set_default_connection(name: str) -> dict:
    """新建数据表接口时使用的连接。"""
    row = sqlite_db.get_connection(name)
    if not row:
        raise AppError(404, "CONNECTION_NOT_FOUND", f"连接「{name}」不存在")
    if not row.get("enabled"):
        raise AppError(
            400, "CONNECTION_DISABLED", f"连接「{name}」已停用，不能设为默认"
        )
    sqlite_db.set_default_connection_name(name)
    STORE.reload(connection_probe=inspect_mod.probe_entity)
    return {"success": True, "name": name, "message": f"已将「{name}」设为默认连接"}


@router.get("/connection/list", summary="全部连接（不含密码）")
def list_connections() -> dict:
    """返回所有数据库连接，附带类型、文件路径、被引用数、是否默认。"""
    default_name = sqlite_db.resolve_default_connection_name()
    items = []
    for row in sqlite_db.list_connections():
        item = _public_connection(row)
        item["entity_count"] = len(sqlite_db.entities_using_connection(row["name"]))
        item["is_default"] = row["name"] == default_name
        items.append(item)
    return {
        "success": True,
        "items": items,
        "default": default_name,
        "db_types": [
            {"value": key, "label": dialect.DB_TYPE_LABELS[key]}
            for key in dialect.DB_TYPES
        ],
        "sqlite_folder": str(DB.sqlite_folder()),
    }


@router.get("/connection/{name}", summary="读取单个连接（不含密码）")
def get_one_connection(name: str) -> dict:
    row = sqlite_db.get_connection(name)
    if not row:
        raise AppError(404, "CONNECTION_NOT_FOUND", f"连接「{name}」不存在")
    item = _public_connection(row)
    item["entities"] = sqlite_db.entities_using_connection(name)
    item["is_default"] = name == sqlite_db.resolve_default_connection_name()
    return {"success": True, "connection": item}


@router.post("/connection/delete", summary="删除连接")
def delete_connection(name: str, confirm: str = "", delete_files: bool = False) -> dict:
    """删除连接。仍有实体引用时拒绝，避免配置指向不存在的连接。

    SQLite 连接默认**只删配置、不删文件**（用户的原始数据由数据中心保管，
    误删不可恢复）。确实要一并清理时显式传 delete_files=true，
    且只有当没有别的连接指向同一个文件时才真的删。
    """
    row = sqlite_db.get_connection(name)
    if not row:
        raise AppError(404, "CONNECTION_NOT_FOUND", f"连接「{name}」不存在")
    if (confirm or "").strip() != name:
        raise AppError(
            400, "CONFIRM_MISMATCH", "删除确认名称与连接名不一致，已取消", {"expected": name}
        )
    used = sqlite_db.entities_using_connection(name)
    if used:
        raise AppError(
            400,
            "CONNECTION_IN_USE",
            f"连接「{name}」仍被 {len(used)} 个数据表接口引用，无法删除",
            {"entities": used},
        )
    db_file_path = row.get("db_file_path") or ""
    deleted = sqlite_db.delete_connection(name)
    DB.reset_pool()
    STORE.reload(connection_probe=inspect_mod.probe_entity)

    removed_files = 0
    file_note = ""
    if dialect.db_type_of(row) == dialect.SQLITE and db_file_path:
        if not delete_files:
            file_note = "；数据库文件仍保留在 sqliteFolder 下"
        elif sqlite_db.count_connection_files(db_file_path) == 0:
            removed_files = _remove_upload_dir(db_file_path)
            file_note = f"；已删除 {removed_files} 个文件"
        else:
            file_note = "；仍被其它连接引用，文件未删除"
    return {
        "success": True,
        "deleted": deleted,
        "removed_files": removed_files,
        "message": f"已删除连接「{name}」{file_note}",
    }


def _remove_upload_dir(db_file_path: str) -> int:
    """删除某次上传的归属目录（目录名就是 db_file_path 的第一段）。"""
    import shutil

    try:
        rel = DB.safe_rel_path(db_file_path)
        folder = rel.split("/")[0]
        target = DB.resolve_file_path(folder)
    except AppError:
        return 0
    root = (DB.sqlite_folder()).resolve()
    # 只允许删除 sqliteFolder 下的**子目录**，绝不碰根目录本身
    if target == root or target.parent != root or not target.is_dir():
        return 0
    count = sum(1 for p in target.rglob("*") if p.is_file())
    try:
        shutil.rmtree(target)
    except OSError:
        return 0
    return count


@router.post("/connection/{name}/allow-execute", summary="设置连接是否允许执行 SQL")
def set_connection_allow_execute(name: str, allow: bool = False) -> dict:
    """开关「允许执行 SQL」授权。

    这是唯一能让连接执行任意 SQL 的开关，默认关闭。
    SQL 控制台页直接勾选即可，不必回到连接页改整条配置。
    """
    row = sqlite_db.get_connection(name)
    if not row:
        raise AppError(404, "CONNECTION_NOT_FOUND", f"连接「{name}」不存在")
    sqlite_db.set_connection_allow_execute(name, allow)
    STORE.reload(connection_probe=inspect_mod.probe_entity)
    log.info("连接「%s」允许执行 SQL = %s", name, allow)
    return {
        "success": True,
        "name": name,
        "allow_execute": allow,
        "message": (
            f"已允许连接「{name}」执行 SQL（请仅用于开发调试）"
            if allow else
            f"已关闭连接「{name}」的 SQL 执行权限"
        ),
    }


@router.post("/connection/{name}/toggle", summary="启用/停用连接")
def toggle_connection(name: str, enabled: bool = True) -> dict:
    row = sqlite_db.get_connection(name)
    if not row:
        raise AppError(404, "CONNECTION_NOT_FOUND", f"连接「{name}」不存在")
    sqlite_db.set_connection_enabled(name, enabled)
    DB.reset_pool()
    STORE.reload(connection_probe=inspect_mod.probe_entity)
    return {"success": True, "enabled": enabled}


@router.post("/entity/set-connection", summary="批量设置数据表接口的连接")
def set_entities_connection(names: list[str], connection_name: str = "default") -> dict:
    """把选中的多个接口批量指向同一个连接。

    典型用法：测试期全部指向测试库；上线时选中正式库批量切换（热插拔）。

    切换前**逐个接口**在目标连接上做结构判定：表在不在、已用列齐不齐、
    SQL 跑不跑得通。任何一个不通过就整批不落库，并把失败清单回给页面
    ——不静默改连接、更不清空任何接口的配置。
    """
    conn = sqlite_db.get_connection(connection_name)
    if not conn:
        raise AppError(
            400, "CONNECTION_NOT_FOUND", f"连接「{connection_name}」不存在"
        )
    if not names:
        raise AppError(400, "EMPTY_SELECTION", "请至少选择一个数据表接口")

    rows = {row["name"]: row for row in sqlite_db.list_entities()}
    missing = [n for n in names if n not in rows]
    if missing:
        raise AppError(
            400, "ENTITY_NOT_FOUND", f"接口不存在：{', '.join(missing)}", {"missing": missing}
        )

    failures: list[dict] = []
    to_change: list[str] = []
    for name in names:
        source = rows[name]
        if (source.get("connection_name") or "") == connection_name:
            continue  # 已经在目标连接上，无需判定也无需改
        entity = Entity.from_row(source)
        entity.connection_name = connection_name
        verdict = check_connection_switch(entity, connection_name)
        if not verdict.get("ok"):
            failures.append(
                {
                    "name": name,
                    "physical_object": entity.physical_object,
                    "is_sql_view": entity.is_sql_view,
                    "issues": verdict.get("issues") or [],
                    "missing": verdict.get("missing") or [],
                }
            )
        else:
            to_change.append(name)

    if failures:
        detail = "；".join(
            f"{f['name']}（{f['issues'][0]['message'] if f['issues'] else '校验未通过'}）"
            for f in failures[:5]
        )
        more = " 等" if len(failures) > 5 else ""
        return {
            "success": False,
            "code": conncheck.CONNECTION_MISMATCH,
            "connection": connection_name,
            "changed": 0,
            "total": len(to_change) + len(failures),
            "failed": len(failures),
            "failures": failures,
            "message": (
                f"{len(failures)} 个接口无法切换到连接「{connection_name}」，"
                f"整批未改动：{detail}{more}"
            ),
        }

    # 只写真正需要改的那些，避免「本来就已在目标连接」的接口被算进改动数
    changed = sqlite_db.set_entities_connection(to_change, connection_name)
    STORE.reload(connection_probe=inspect_mod.probe_entity)
    return {
        "success": True,
        "changed": changed,
        "skipped": len(names) - len(to_change),
        "connection": connection_name,
        "message": f"已将 {changed} 个接口切换到连接「{connection_name}」"
        if changed
        else f"选中的接口都已经在连接「{connection_name}」上，无需切换",
    }


def _validate_connection_fields(payload: ConnectionRequest, db_type: str) -> None:
    """按数据库类型校验必填项，避免存下一条永远连不上的配置。"""
    if db_type == dialect.SQLITE:
        rel = (payload.db_file_path or "").strip()
        if not rel:
            raise AppError(
                400,
                "DB_FILE_REQUIRED",
                "SQLite 是文件数据库：请先「上传数据库文件」，再保存连接",
            )
        # 路径必须落在 sqliteFolder 下，且文件必须真实存在（不允许存空路径）
        DB.resolve_file_path(rel)
        sqlite_file.existing_file(rel)
        return
    missing = [
        label
        for label, value in (
            ("服务器", payload.server),
            ("数据库名", payload.database),
        )
        if not str(value or "").strip()
    ]
    if missing:
        raise AppError(
            400,
            "REQUIRED_FIELD_MISSING",
            f"{dialect.DB_TYPE_LABELS.get(db_type, db_type)} 连接缺少：{'、'.join(missing)}",
        )


@router.post("/connection/save", summary="保存连接并重建连接池")
def save_connection(payload: ConnectionRequest) -> dict:
    """保存连接。三种数据库共用这一个接口：

    - sqlserver / mysql：需要服务器、库名、账号密码；
    - sqlite：不需要服务器与密码，但**必须先上传文件**，
      由 /admin/api/connection/upload-sqlite 落盘后把相对路径带回来。
    """
    db_type = _normalize_connection_type(payload)
    original = payload.original_name or payload.name
    existing = sqlite_db.get_connection(original) or {}
    _validate_connection_fields(payload, db_type)

    is_file_db = db_type == dialect.SQLITE
    if is_file_db or not payload.password:
        # 文件库没有密码；其它库留空表示沿用已保存的密文
        if is_file_db:
            password_enc = ""
        else:
            password_enc = existing.get("password_enc") or ""
            if not password_enc:
                raise AppError(400, "PASSWORD_REQUIRED", "首次配置必须提供密码")
    else:
        try:
            password_enc = encrypt_password(payload.password)
        except RuntimeError as exc:
            raise AppError(400, "SECRET_KEY_MISSING", str(exc)) from exc

    try:
        sqlite_db.upsert_connection(
            {
                "name": payload.name,
                "db_type": db_type,
                "driver": (payload.driver or "") if not is_file_db else "",
                "server": (payload.server or "") if not is_file_db else "",
                "port": None if is_file_db else payload.port,
                "database": (payload.database or "") if not is_file_db else "",
                "username": (payload.username or "") if not is_file_db else "",
                "password_enc": password_enc,
                "password_key_env": SETTINGS.secret_key_env,
                "options": json.dumps(payload.options, ensure_ascii=False)
                if payload.options
                else None,
                "db_file_path": (payload.db_file_path or "").strip() or None,
                "original_path": (payload.original_path or "").strip() or None,
                "enabled": 1 if payload.enabled else 0,
                # 权限开关：是否允许经本服务执行任意 SQL（默认关闭）
                "allow_execute": 1 if payload.allow_execute else 0,
            },
            original_name=original if existing else None,
        )
    except ValueError as exc:
        raise AppError(400, "NAME_EXISTS", str(exc)) from exc

    # 改名后，引用旧名的实体要跟着改，否则会指向不存在的连接
    renamed = existing and original != payload.name
    if renamed:
        refs = sqlite_db.entities_using_connection(original)
        if refs:
            sqlite_db.set_entities_connection(refs, payload.name)

    DB.reset_pool()
    STORE.reload(connection_probe=inspect_mod.probe_entity)
    msg = "连接已保存，连接池已重建"
    if renamed:
        msg += f"；已同步更新 {len(sqlite_db.entities_using_connection(payload.name))} 个接口的引用"
    return {
        "success": True,
        "message": msg,
        "renamed": bool(renamed),
        "db_type": db_type,
        "db_file_path": payload.db_file_path or None,
    }


@router.post("/connection/test", summary="测试连接（独立短连接）")
async def test_connection(request: Request, body: ConnectionRequest | None = None) -> dict:
    """测试连接。三种数据库都走 DB.test_connection。

    两种用法（与旧版兼容）：
    - **带 body**：测试表单里尚未保存的参数（body 里显式给了 db_type / server /
      db_file_path 等）。db_type 有默认值，所以不能只靠「body 非空」判断，
      必须看有没有真正的表单内容——否则一个空 POST 会被误当成
      "要测试 SQL Server"。
    - **不带 body 或 body 为空**：测试当前默认连接（query 参数 name 可指定其它连接）。

    文件库会额外返回文件路径、大小与表数量。
    """
    # 读取原始请求体：FastAPI 对 ``body: X | None`` 在空 body 时给 None，
    # 但如果客户端发了 ``{}`` 或只有查询串，也可能给出默认值对象。
    raw = await request.body()
    has_body = bool(raw and raw.strip() not in (b"", b"{}", b"null"))

    if has_body and body is not None and _has_form_content(body):
        db_type = _normalize_connection_type(body)
        saved = sqlite_db.get_connection(body.name) or {}
        password_enc = saved.get("password_enc") or ""
        if body.password:
            try:
                password_enc = encrypt_password(body.password)
            except RuntimeError as exc:
                raise AppError(400, "SECRET_KEY_MISSING", str(exc)) from exc
        config = {
            "name": body.name,
            "db_type": db_type,
            "driver": body.driver,
            "server": body.server,
            "port": body.port,
            "database": body.database,
            "username": body.username,
            "password_enc": password_enc,
            "options": body.options,
            "db_file_path": (body.db_file_path or "").strip() or None,
            "enabled": 1 if body.enabled else 0,
        }
        result = DB.test_connection(config)
        return {"success": True, "result": result}

    # 测已保存的连接：默认连接，或 name 指定的连接
    target = (request.query_params.get("name") or "").strip()
    if target:
        row = sqlite_db.get_connection(target)
        if not row:
            raise AppError(404, "CONNECTION_NOT_FOUND", f"连接「{target}」不存在")
    else:
        default_name = sqlite_db.resolve_default_connection_name()
        row = sqlite_db.get_connection(default_name) if default_name else None
        target = default_name or ""
    if not row:
        raise AppError(400, "CONNECTION_NOT_CONFIGURED", "尚未保存任何连接")
    result = DB.test_connection(row)
    sqlite_db.record_connection_test(target or "default", bool(result.get("ok")))
    return {"success": True, "connection": target, "result": result}


def _has_form_content(body: ConnectionRequest) -> bool:
    """判断请求里是否带了表单参数（与"空 body 测已存连接"区分开）。"""
    return bool(
        body.db_type
        or body.server
        or body.database
        or (body.db_file_path or "").strip()
        or body.driver
    )


@router.post("/connection/upload-sqlite", summary="上传 SQLite 数据库文件")
async def upload_sqlite(
    request: Request,
    file: UploadFile = File(..., description="SQLite 数据库文件（.db/.sqlite/.sqlite3）"),
    name: str = Form("", description="保存成功后可选的连接名，仅用于回显"),
    db_file_path: str = Form("", description="覆盖上传：目标连接的相对路径（可选）"),
    original_path: str = Form("", description="原始路径；留空则用服务端收到的临时路径"),
) -> dict:
    """接收用户上传的 SQLite 文件，落盘到 sqliteFolder，返回相对路径。

    落盘规则（需求原文）：
    - 在 sqliteFolder 下新建一个以「机器IP+yyMMddHHmmss」命名的文件夹，
      IP 里的 ``.`` 用 ``_`` 替代，例如 ``10_0_0_5+260101120000``；
    - 用户提交的数据库文件就放在这个文件夹里；
    - 数据中心记录**原始路径**（用户机器上的路径），存进 data_connection.original_path。

    覆盖上传：传 db_file_path（某个已有连接指向的相对路径）时，
    文件写进它的归属目录并沿用原文件名，用于"用户改了数据重新传一份"。
    数据库里已有的数据不会被清空——同名文件直接替换，其它文件保留。

    本接口只做落盘与轻校验，不创建连接；保存仍走 /connection/save。
    """
    if not file or not file.filename:
        raise AppError(400, "FILE_REQUIRED", "请选择要上传的数据库文件")

    ip = DB.client_ip(request)
    original_path = (original_path or "").strip()
    recorded_original = original_path or file.filename
    # 后缀以「原始路径」为准；用户没填时退回浏览器给的文件名。
    # 用纯字符串切分：原始路径带反斜杠（D:\data\erp.db），
    # PosixPath 不认为反斜杠是分隔符，拿不到后缀。
    def _suffix(text: str) -> str:
        cleaned = str(text or "").replace("\\", "/").strip().strip('"').strip("'")
        base = cleaned.rsplit("/", 1)[-1]
        return ("." + base.rsplit(".", 1)[1].lower()) if "." in base else ""

    if _suffix(recorded_original) not in dialect.SQLITE_SUFFIXES:
        if _suffix(file.filename) not in dialect.SQLITE_SUFFIXES:
            raise AppError(
                400,
                "BAD_FILE_TYPE",
                f"只接受 SQLite 数据库文件（{'、'.join(dialect.SQLITE_SUFFIXES)}），"
                f"收到：{file.filename}",
                {"allowed": list(dialect.SQLITE_SUFFIXES)},
            )
        recorded_original = file.filename

    target_rel = (db_file_path or "").strip()
    if target_rel:
        # 覆盖上传：写回原有归属目录，沿用原文件名（数据文件不散落）
        safe_target = DB.safe_rel_path(target_rel)
        target_path = DB.resolve_file_path(safe_target)
        dest = target_path.parent
        folder_rel = dest.name
        stored_name = target_path.name
    else:
        folder_rel, dest = DB.new_upload_dir(ip)
        stored_name = file.filename.replace("\\", "/").rsplit("/", 1)[-1]

    uploaded = DB.save_upload(
        file,
        stored_name=stored_name,
        dest_dir=dest,
        allowed_suffixes=dialect.SQLITE_SUFFIXES,
        original_path=recorded_original,
    )

    # 轻校验：必须能被 sqlite3 打开且含有正常的表结构
    quick = _quick_check(uploaded.file_path)
    if not quick["ok"]:
        # 校验失败不要留下坏文件
        try:
            uploaded.file_path.unlink()
        except OSError:
            pass
        return {
            "success": False,
            "code": "BAD_SQLITE_FILE",
            "message": quick["error"],
            "original_path": recorded_original,
        }

    return {
        "success": True,
        "message": f"文件已保存到 sqliteFolder/{uploaded.file_rel}",
        # 保存连接时把这个值原样带回来（相对路径）
        "db_file_path": uploaded.file_rel,
        "folder": folder_rel,
        "file_name": uploaded.file_path.name,
        "size": uploaded.size,
        "original_path": recorded_original,
        "client_ip": ip,
        "tables": quick.get("tables"),
        "connection_name": name or None,
    }


@router.post("/connection/create-sqlite", summary="新建空的 SQLite 数据库（只填文件名）")
def create_sqlite_db(
    request: Request,
    file_name: str = Form("", description="数据库文件名，如 客户台账.db；留空默认 data.db"),
    original_path: str = Form("", description="原始路径；留空则自动记为 sqliteFolder 下的路径"),
    new_folder: bool = Form(False, description="true=另建 IP+时间戳 目录；false=放进库根目录"),
    overwrite: bool = Form(False, description="同名文件已存在时是否覆盖"),
) -> dict:
    """不上传文件，只给一个文件名，就在 sqliteFolder 下建一个空库。

    与 upload-sqlite 的区别：
    - 不接收文件，库是**新建的空库**（没有任何业务表，只有合法的 SQLite 文件头）；
    - 文件名由用户填（``客户台账`` / ``客户台账.db`` 都行，无后缀自动补 ``.db``）；
      只取最后一段，``D:\\data\\erp.db`` 会按 ``erp.db`` 处理，杜绝路径逃逸；
    - new_folder=false（默认）直接放在 sqliteFolder 根下，文件名即身份，
      适合「一个库一个文件」的长期用法；true 则沿用上传那套
      ``sqliteFolder/<IP+yyMMddhhmmss>/`` 目录，避免不同客户端撞名。

    返回的 db_file_path 原样带回 /connection/save 即可完成配置；
    本接口同样只落盘、不建连接。
    """
    raw_name = (file_name or "").strip().strip('"').strip("'")
    name = DB.safe_file_name(raw_name or "data.db")

    if new_folder:
        folder_rel, dest = DB.new_upload_dir(DB.client_ip(request))
    else:
        folder_rel, dest = "", DB.ensure_folder()

    rel = f"{folder_rel}/{name}" if folder_rel else name
    try:
        created = sqlite_file.create_empty(rel, overwrite=bool(overwrite))
    except AppError:
        # 白建了目录就顺手清掉，别在 sqliteFolder 里留垃圾
        if folder_rel and dest.is_dir() and not any(dest.iterdir()):
            try:
                dest.rmdir()
            except OSError:
                pass
        raise

    recorded_original = (original_path or "").strip() or created["file_path"]
    return {
        "success": True,
        "message": f"已新建空数据库 sqliteFolder/{created['db_file_path']}",
        "db_file_path": created["db_file_path"],
        "folder": folder_rel,
        "file_name": created["file_name"],
        "size": created["size"],
        "tables": created["tables"],
        "original_path": recorded_original,
        "client_ip": DB.client_ip(request),
    }


def _quick_check(path) -> dict:
    """打开文件核对是 SQLite 库，并数一下表数量（只读）。"""
    import sqlite3

    try:
        conn = sqlite_file.connect(path, readonly=True)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"不是有效的 SQLite 文件：{exc}"}
    try:
        tables = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchone()[0]
        return {"ok": True, "tables": int(tables)}
    except sqlite3.Error as exc:
        return {"ok": False, "error": f"不是有效的 SQLite 文件：{exc}"}
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------- 实体


@router.get("/project/list", summary="项目列表（含接口数量）")
def list_projects() -> dict:
    from ..services import project as project_service

    return {
        "success": True,
        "items": project_service.list_projects(),
        "uncategorized": project_service.UNCATEGORIZED,
    }


@router.post("/project/create", summary="新建项目")
def create_project(name: str) -> dict:
    from ..services import project as project_service

    return project_service.create_project(name)


@router.post("/project/rename", summary="项目改名（批量改接口名前缀）")
def rename_project(old: str, new: str) -> dict:
    from ..services import project as project_service

    # 必须传 probe 触发 STORE 重载：缓存不刷新，新项目标签下查不到接口
    return project_service.rename_project(old, new, reload_probe=inspect_mod.probe_entity)


@router.post("/project/move", summary="批量把接口迁移或复制到另一个项目")
def move_entities_to_project(names: list[str], project: str, copy: bool = False) -> dict:
    """把选中的接口迁移到目标项目，接口名前缀随项目自动改写。

    - copy=false（默认）：**移动**——原接口改名并换项目；
    - copy=true：**复制**——原接口保持不变，另建一套带新前缀的接口。

    复制常用于建镜像项目（如 erp_debug）做调试，
    前端改 DCLinkor.projectName 即可在两套接口间切换。

    任何一条撞名都整批拒绝，不做部分处理。
    """
    from ..services import project as project_service

    if copy:
        return project_service.copy_entities_to_project(
            names, project, reload_probe=inspect_mod.probe_entity
        )
    return project_service.move_entities(
        names, project, reload_probe=inspect_mod.probe_entity
    )


@router.post("/project/delete", summary="删除空项目")
def delete_project(name: str) -> dict:
    from ..services import project as project_service

    result = project_service.delete_project(name)
    # 删项目不影响接口本身，但空项目登记变了，重载一次保证快照一致
    STORE.reload(connection_probe=inspect_mod.probe_entity)
    return result


@router.get("/entity/list", summary="实体配置列表")
def list_entities() -> dict:
    """返回全部配置，附 id（前端编辑时须带回，用于按 id 定位）。"""
    rows = {row["name"]: row for row in sqlite_db.list_entities()}
    items = []
    for entity in STORE.entities():
        item = entity.summary()
        item["id"] = (rows.get(entity.name) or {}).get("id")
        items.append(item)
    return {"success": True, "items": items}


@router.get("/entity/{name}", summary="读取单个实体配置")
def get_entity(name: str) -> dict:
    entity = STORE.get_entity(name)
    if not entity:
        raise AppError(404, "ENTITY_NOT_FOUND", f"实体「{name}」不存在")
    item = entity.summary()
    row = sqlite_db.get_entity_row(name)
    item["id"] = (row or {}).get("id")
    return {"success": True, "entity": item}


@router.post("/entity/{name}/delete", summary="删除配置（需二次确认名称）")
def delete_entity(name: str, confirm: str = "") -> dict:
    """按名称删除配置。**只删配置，不触碰 SQL Server 中的业务数据。**

    要求 confirm 与名称完全一致，避免误删。
    """
    row = sqlite_db.get_entity_row(name)
    if not row:
        raise AppError(404, "ENTITY_NOT_FOUND", f"实体「{name}」不存在")
    if (confirm or "").strip() != name:
        raise AppError(
            400,
            "CONFIRM_MISMATCH",
            "删除确认名称与配置名称不一致，已取消删除",
            {"expected": name, "received": confirm},
        )
    deleted = sqlite_db.delete_entity(int(row["id"]))
    STORE.reload(connection_probe=inspect_mod.probe_entity)
    return {
        "success": True,
        "deleted": deleted,
        "message": f"已删除配置「{name}」（业务库中的数据未受影响）",
    }


@router.post("/entity/{name}/copy", summary="复制配置")
def copy_entity(name: str, new_name: str = "") -> dict:
    """复制一份配置，便于在相似表上快速起步。

    new_name 为空时自动生成「原名_副本」「原名_副本2」…
    """
    row = sqlite_db.get_entity_row(name)
    if not row:
        raise AppError(404, "ENTITY_NOT_FOUND", f"实体「{name}」不存在")

    target = (new_name or "").strip()
    if not target:
        target = f"{name}_副本"
        index = 2
        while sqlite_db.get_entity_row(target):
            target = f"{name}_副本{index}"
            index += 1
            if index > 100:
                raise AppError(400, "BAD_NAME", "无法生成可用的副本名称，请手动指定")
    elif sqlite_db.get_entity_row(target):
        raise AppError(400, "NAME_EXISTS", f"名称「{target}」已存在")

    payload = {k: v for k, v in row.items() if k not in ("id", "created_at", "updated_at")}
    payload["name"] = target
    new_id = sqlite_db.upsert_entity(payload)
    STORE.reload(connection_probe=inspect_mod.probe_entity)
    return {"success": True, "id": new_id, "name": target, "message": f"已复制为「{target}」"}


@router.get("/entity-export", summary="导出全部配置为 JSON")
def export_entities() -> dict:
    """导出配置（不含密码等敏感信息，只含实体配置）。"""
    rows = sqlite_db.list_entities()
    entities = []
    for row in rows:
        item = {k: v for k, v in row.items() if k not in ("id", "created_at", "updated_at")}
        entities.append(item)
    return {
        "success": True,
        "format": "datacentor-entities",
        "version": 1,
        "exported_at": datetime.now().isoformat(timespec="seconds"),
        "count": len(entities),
        "entities": entities,
    }


def _probe_physical_object(connection_name: str, physical_object: str) -> str | None:
    """核验物理表/视图是否真实存在。

    - 返回 None：核验通过，对象存在；
    - 返回字符串：**确定不存在**（库连得上但没有这个对象）；
    - 返回 None 且标记为不确定时由调用方保留配置（见 _verify_object）。

    设计原则：只拒绝「确定不存在」的配置。连不上库属于环境问题，
    不应因此把用户整批配置都拒掉。
    """
    try:
        config, _ = _resolve_connection(connection_name or None)
        if not config:
            return None  # 无连接配置属于环境问题，不据此拒绝
        with inspect_mod._scope(config, readonly=True) as conn:
            if not DB.fetch_columns(conn, config, physical_object):
                return "库中找不到该对象（或当前账号无权查看）"
        return None
    except AppError:
        return None  # 连接/解密失败属于环境问题，不据此拒绝
    except Exception:  # noqa: BLE001 - 业务库不可用时不应阻断导入
        return None


@router.post("/entity-import", summary="导入配置（自动生成或覆盖）")
def import_entities(payload: dict, mode: str = "merge") -> dict:
    """导入配置文件。

    mode=merge（默认）：同名则更新（保留原 id），不同名则新增
    mode=replace：先清空全部配置再导入（危险，需 confirm=REPLACE 一起传）
    """
    items = payload.get("entities")
    if not isinstance(items, list):
        raise AppError(400, "BAD_FORMAT", "配置文件中缺少 entities 数组")

    if mode not in ("merge", "replace"):
        raise AppError(400, "BAD_MODE", "mode 只能是 merge 或 replace")
    if mode == "replace" and payload.get("confirm") != "REPLACE":
        raise AppError(
            400,
            "CONFIRM_REQUIRED",
            "覆盖导入需在请求体中同时传 confirm=REPLACE",
        )

    # 是否核验物理对象真实存在。默认核验（防止导入指向不存在表的配置）；
    # 连不上库时可用 skip_unverified=true 跳过，避免整批无法导入。
    verify = not bool(payload.get("skip_unverified"))
    # 同一连接+对象的核验结果缓存，避免重复探测
    probe_cache: dict[tuple[str, str], str | None] = {}

    allowed = {
        "name", "project", "module", "connection_name", "physical_object",
        "identity_key", "dedup_key", "dedup_index", "dedup_action", "allow_query",
        "allow_save", "allow_delete", "readable_columns", "writable_columns",
        "required_columns", "default_order", "auto_fill", "version_column",
        "enabled", "description",
    }
    created = updated = skipped = 0
    errors: list[dict] = []

    if mode == "replace":
        for row in sqlite_db.list_entities():
            sqlite_db.delete_entity(int(row["id"]))

    # 文件内重名：同名两条会静默互相覆盖，必须拒绝后一条
    seen_names: dict[str, int] = {}

    for index, item in enumerate(items):
        if not isinstance(item, dict):
            errors.append({"index": index, "error": "不是对象"})
            skipped += 1
            continue
        clean = {k: v for k, v in item.items() if k in allowed}
        name = str(clean.get("name") or "").strip()
        if not name:
            errors.append({"index": index, "error": "缺少 name"})
            skipped += 1
            continue
        clean["name"] = name

        # 文件内重名检测：后一条会覆盖前一条，属于隐性数据丢失
        if name in seen_names:
            errors.append(
                {
                    "index": index,
                    "name": name,
                    "error": f"与第 {seen_names[name]} 条重名，已跳过（同名后写入会覆盖前一条）",
                }
            )
            skipped += 1
            continue

        # 物理对象必填：缺失会让后续写入撞 NOT NULL 约束，整批失败
        physical = str(clean.get("physical_object") or "").strip()
        if not physical:
            errors.append(
                {"index": index, "name": name, "error": "缺少 physical_object（物理表/视图名）"}
            )
            skipped += 1
            continue
        clean["physical_object"] = physical

        # 项目名：留空视为未分类，并登记为项目，避免导入后标签丢失
        project = str(clean.get("project") or "").strip() or "未分类"
        clean["project"] = project

        # 物理对象必须真实存在：配置指向不存在的表/视图时，调用必然失败，
        # 与其导入后留一条坏配置，不如当场拒绝这一条（其余照常导入）。
        if verify:
            conn_name = str(
                clean.get("connection_name") or ""
            ).strip() or (sqlite_db.resolve_default_connection_name() or "")
            cache_key = (conn_name, physical)
            if cache_key not in probe_cache:
                probe_cache[cache_key] = _probe_physical_object(conn_name, physical)
            problem = probe_cache[cache_key]
            if problem:
                errors.append(
                    {
                        "index": index,
                        "name": name,
                        "error": f"物理对象「{physical}」不可用：{problem}",
                    }
                )
                skipped += 1
                continue

        seen_names[name] = index
        # 列表字段统一为 JSON 文本
        for key in ("identity_key", "dedup_key", "readable_columns",
                    "writable_columns", "required_columns"):
            if isinstance(clean.get(key), list):
                clean[key] = json.dumps(clean[key], ensure_ascii=False)
        for key in ("auto_fill",):
            if isinstance(clean.get(key), dict):
                clean[key] = json.dumps(clean[key], ensure_ascii=False)
        for key in ("allow_query", "allow_save", "allow_delete", "enabled"):
            if key in clean and isinstance(clean[key], bool):
                clean[key] = 1 if clean[key] else 0

        existing = sqlite_db.get_entity_row(name)
        try:
            if existing:
                target_id = int(existing["id"])
                sqlite_db.upsert_entity(clean, entity_id=target_id)
                updated += 1
            else:
                sqlite_db.upsert_entity(clean)
                created += 1
        except (ValueError, KeyError) as exc:
            errors.append({"index": index, "name": name, "error": str(exc)})
            skipped += 1
        else:
            # 配置里出现的项目名登记为空项目，避免项目标签缺失
            if project != "未分类":
                sqlite_db.add_empty_project(project)

    if mode == "replace":
        # 覆盖导入后，配置里不再出现的项目要清理掉（否则留下空标签）
        kept = {
            str(row.get("project") or "未分类") for row in sqlite_db.list_entities()
        }
        for empty_name in sqlite_db.list_empty_projects():
            if empty_name not in kept:
                sqlite_db.remove_empty_project(empty_name)

    STORE.reload(connection_probe=inspect_mod.probe_entity)
    return {
        "success": True,
        "created": created,
        "updated": updated,
        "skipped": skipped,
        "errors": errors,
        "message": f"导入完成：新增 {created}，更新 {updated}，跳过 {skipped}",
    }


@router.post("/entity/ai-suggest", summary="AI 自动配置（本地千问）")
def ai_suggest(physical_object: str, project: str = "", business: str = "") -> dict:
    """根据物理表结构 + 样例行，由本地千问生成接口配置建议。

    两个参数职责不同，不要混用：
      business —— 用户填的**业务名**，直接作为 module，并作为 AI 起接口名的语义依据；
      project  —— 所属项目（一般由前端传入当前项目标签），**仅作背景提示**。
                  项目前缀不在这里加，保存时由 with_project_prefix() 统一补。

    接口名由模型生成业务语义名，**刻意不含物理表名**（物理表名只在后台可见）。
    只返回建议，不落库；前端回填表单后由用户确认保存。
    """
    from ..services import ai as ai_service
    from ..services import ai_config as ai_config_service

    if not ai_service.is_enabled():
        raise AppError(400, "AI_DISABLED", "AI 功能已关闭（环境变量 DC_AI_DISABLED）")
    try:
        return ai_config_service.suggest(
            physical_object,
            project=(project or "").strip() or None,
            business=(business or "").strip() or None,
        )
    except ai_service.AIError as exc:
        raise AppError(
            502, "AI_ERROR", exc.message, {"detail": exc.detail[:800]} if exc.detail else {}
        ) from exc


@router.get("/modules", summary="已有模块清单（供选择所属项目）")
def list_modules() -> dict:
    """返回配置中已出现的模块名及其接口数量，用于弹窗里的下拉选择。"""
    counts: dict[str, int] = {}
    for entity in STORE.entities():
        module = (entity.module or "未分类").strip()
        counts[module] = counts.get(module, 0) + 1
    items = [{"name": k, "count": v} for k, v in sorted(counts.items(), key=lambda x: -x[1])]
    return {"success": True, "items": items}


@router.get("/ai-status", summary="AI 服务状态")
def ai_status() -> dict:
    from ..services import ai as ai_service

    cfg = ai_service.ai_config()
    ocr_cfg = ai_service.ocr_config()
    return {
        "success": True,
        "enabled": ai_service.is_enabled(),
        "model": cfg["model"],
        "url": cfg["url"],
        "has_key": bool(cfg["api_key"]),
        # 多模态（发票 OCR）走同一台机器上的另一个模型
        "ocr_model": ocr_cfg["model"],
        "ocr_url": ocr_cfg["url"],
    }


@router.post("/ai/ocr", summary="多模态转发：图片/PDF → 文字（发票识别用）")
def ai_ocr(payload: dict) -> dict:
    """把「提示词 + N 张图」转发给多模态模型，返回识别出的文字。

    为什么单开一个接口：``/ai/chat`` 只能发纯文本，而 OCR 模型要求
    content 是数组且含 ``image_url`` 项。浏览器又不能直连模型服务
    （跨域 / file:// 拦截 / 网络隔离），所以由数据中心转发。

    请求体：
      images  —— 可选，**推荐**；``data:...`` 字符串数组，一次全发
      image   —— 可选，单张图（向后兼容，等价于 images 长度为 1）
      prompt  —— 可选，识别要求；不传用默认提示词

    glm-ocr-pages 内部会并发处理多页/多图，返回按 ``--- page k/n ---``
    分段；所以调用方应一次发全部图片，不要再在外面套一层并发。

    只转发文本 + 图片，模型名由 ``DC_OCR_MODEL`` 固定，前端无法指定，
    避免这个口子被当成任意模型 / 任意 URL 的代理。
    """
    from ..services import ai as ai_service

    if not isinstance(payload, dict):
        raise AppError(400, "BAD_REQUEST", "请求体必须是 JSON 对象")

    raw_images = payload.get("images")
    if raw_images is None:
        single = str(payload.get("image") or "").strip()
        images = [single] if single else []
    elif isinstance(raw_images, list):
        images = [str(x or "").strip() for x in raw_images]
    else:
        raise AppError(400, "BAD_REQUEST", "images 必须是字符串数组")

    images = [x for x in images if x]
    if not images:
        raise AppError(
            400, "BAD_REQUEST",
            "缺少 images（data:... 字符串数组）或 image（单张）",
        )
    for item in images:
        if not item.startswith("data:"):
            raise AppError(
                400, "BAD_REQUEST",
                "图片必须是 data: 开头的 base64 内联数据（不接受外链）",
            )
    if not ai_service.is_enabled():
        raise AppError(400, "AI_DISABLED", "AI 功能已关闭（环境变量 DC_AI_DISABLED）")

    prompt = str(payload.get("prompt") or "").strip() or (
        "请完整识别图中所有文字，按从上到下、从左到右的顺序逐行输出，"
        "保留原有行列结构，不要总结、不要翻译、不要补全。"
    )

    try:
        content = ai_service.chat_image(prompt, images)
    except ai_service.AIError as exc:
        raise AppError(
            502, "AI_ERROR", exc.message,
            {"detail": exc.detail[:800]} if exc.detail else {},
        ) from exc

    return {
        "success": True,
        "content": content,
        "model": ai_service.ocr_config()["model"],
        "images": len(images),
    }


@router.post("/ai/chat", summary="通用 AI 对话（本地千问优先，云端兜底）")
def ai_chat(payload: dict) -> dict:
    """给浏览器页面用的大模型代理。

    为什么需要它：本地千问的响应没有 CORS 头，``file://`` 页面直接
    fetch 会被浏览器拦成 "Failed to fetch"。统一由数据中心转发后，
    前端只和同源（或已允许跨域）的数据中心通信，换模型/地址也只改一处。

    请求体：
      system  —— 系统提示词（可选）
      user    —— 用户提示词（必填）
      json    —— 为 true 时尝试把回复解析成 JSON，放在 json 字段返回

    说明：两个模型的输出长度参数名不同（本地 num_predict / 云端 max_tokens），
    这些差异由 services.ai 内部处理，调用方不用关心。
    """
    from ..services import ai as ai_service

    if not isinstance(payload, dict):
        raise AppError(400, "BAD_REQUEST", "请求体必须是 JSON 对象")
    user = str(payload.get("user") or "").strip()
    system = str(payload.get("system") or "").strip()
    if not user:
        raise AppError(400, "BAD_REQUEST", "缺少 user（提示词）")
    if not ai_service.is_enabled():
        raise AppError(400, "AI_DISABLED", "AI 功能已关闭（环境变量 DC_AI_DISABLED）")

    try:
        content = ai_service.chat(system or "你是助手。", user)
    except ai_service.AIError as exc:
        raise AppError(
            502, "AI_ERROR", exc.message,
            {"detail": exc.detail[:800]} if exc.detail else {},
        ) from exc

    result: dict = {"success": True, "content": content, "model": ai_service.ai_config()["model"]}
    if payload.get("json"):
        try:
            result["json"] = ai_service.extract_json(content)
        except Exception as exc:  # noqa: BLE001
            result["json"] = None
            result["json_error"] = str(exc)
    return result


@router.post("/entity/save", summary="保存实体配置（保存即校验）")
def save_entity(payload: EntityRequest) -> dict:
    from ..services import project as project_service

    raw_name = payload.name.strip()
    project = (payload.project or "").strip() or project_service.UNCATEGORIZED

    # 命名规则：接口名 = 「项目名_接口名」。已有前缀则不重复添加。
    # 改名已有接口时，若名称变化仅因前缀调整，也按此规则处理。
    final_name = project_service.with_project_prefix(project, raw_name)

    # ---- 防止「未回填的空字段」冲掉已有配置 ----
    #
    # 页面上的联合主键 / 防重键 / 可读可写字段等，都是「按物理表结构渲染的多选框」。
    # 一旦字段列表没渲染出来（换库后表名对不上、预览失败、用户没等加载完就点保存），
    # 这些框是空的，collect() 就会提交空数组——旧逻辑照单全收，把配置清空，
    # 而接口又返回 success，用户以为存的是对的。
    #
    # 这里按「提交空 = 未提供」处理：仅对已有配置生效，沿用库里的值。
    # 要真正清空某个字段，需传显式清空标记（见 clear_fields）。
    preserved: list[str] = []
    if payload.id is not None:
        existing_row = sqlite_db.get_entity_row_by_id(payload.id)
        if existing_row:
            clear = {c for c in (payload.clear_fields or [])}
            for field in (
                "identity_key", "dedup_key", "readable_columns",
                "writable_columns", "required_columns",
            ):
                if field in clear:
                    continue
                submitted = getattr(payload, field) or None
                if submitted:
                    continue  # 本次提交有值，按提交的来
                kept_list = Entity.from_row(existing_row).to_row()[field]
                kept = json.loads(kept_list) if kept_list else []
                if kept:
                    setattr(payload, field, kept)
                    preserved.append(field)

    entity = Entity(
        name=final_name,
        project=project,
        module=(payload.module or "").strip(),
        physical_object=payload.physical_object.strip(),
        sql_text=(payload.sql_text or "").strip() or None,
        # 未指定连接时用默认连接，而不是硬编码 "default"
        connection_name=(payload.connection_name or "").strip()
        or sqlite_db.resolve_default_connection_name()
        or "default",
        identity_key=[c for c in payload.identity_key if c],
        dedup_key=[c for c in payload.dedup_key if c],
        dedup_index=(payload.dedup_index or None),
        dedup_action=payload.dedup_action,
        allow_query=payload.allow_query,
        # SQL 视图只读：无论前端勾了什么，都不允许写
        allow_save=payload.allow_save and not (payload.sql_text or "").strip(),
        allow_delete=payload.allow_delete and not (payload.sql_text or "").strip(),
        readable_columns=[c for c in (payload.readable_columns or []) if c],
        writable_columns=[c for c in (payload.writable_columns or []) if c],
        required_columns=[c for c in payload.required_columns if c],
        default_order=(payload.default_order or "").strip() or None,
        auto_fill=payload.auto_fill,
        version_column=(payload.version_column or "").strip() or None,
        enabled=payload.enabled,
        description=payload.description,
    )

    # 1) 静态校验
    issues = validator.validate_static(entity)
    if validator.has_errors(issues):
        return {
            "success": False,
            "code": "CONFIG_INVALID",
            "message": "配置校验未通过，未保存",
            "issues": [i.to_dict() for i in issues],
        }

    # 1.5) 连接变了：先在新连接上做结构判定，不通过就拒绝保存。
    #
    # 必须放在库校验（下面 2)/3)）之前：连接变更是**原因**，缺列只是它的
    # **表现**。先判定能让用户看到「换的这个连接缺了哪些列」，而不是笼统的
    # 「列不存在」；也保证判定不通过时一枚都不落库。
    # 切换数据库连接是「同结构迁移」，不是换一张表：配置里的联合主键、
    # 防重键、可读可写字段都必须在目标库里原样成立。
    connection_changed = False
    # 新建接口（没有 id）也按「连接刚确定」对待：这时更要知道目标库通不通，
    # 否则接口会被建在一个连不上的库上，等到业务调用才发现。
    strict_connection = payload.id is None
    if payload.id is not None:
        previous_row = sqlite_db.get_entity_row_by_id(payload.id)
        if previous_row:
            previous = Entity.from_row(previous_row)
            connection_changed = previous.connection_name != entity.connection_name
            strict_connection = connection_changed
            if connection_changed:
                verdict = check_connection_switch(
                    entity,
                    entity.connection_name,
                    baseline_columns=_saved_baseline_columns(previous),
                )
                if not verdict.get("ok"):
                    return {
                        "success": False,
                        "code": conncheck.CONNECTION_MISMATCH,
                        "message": (
                            f"切换连接「{previous.connection_name}」→"
                            f"「{entity.connection_name}」未通过校验，未保存"
                        ),
                        "issues": verdict.get("issues") or [],
                        "connection_check": verdict,
                    }

    # 2) SQL 视图：只读校验 + 执行 LIMIT 0 解析列（保存即验证，坏 SQL 进不了库）
    config = STORE.get_connection(entity.connection_name)
    parsed_columns: list[str] = []
    if entity.is_sql_view:
        from ..core import sqlview

        # db_type 平时由 STORE.reload() 按连接回填；保存时是新对象，需手动补，
        # 否则方言判断会退回默认的 sqlserver（会生成 MySQL 不认的 TOP 语法）。
        entity.db_type = dialect.db_type_of(config)

        # 只读校验：不通过直接拒绝保存
        try:
            entity.sql_text = sqlview.check_readonly(entity.sql_text)
        except AppError as exc:
            return {
                "success": False,
                "code": exc.code,
                "message": exc.message,
                "issues": [],
            }

        if not config:
            return {
                "success": False,
                "code": "CONNECTION_NOT_FOUND",
                "message": f"连接「{entity.connection_name}」不存在，无法校验 SQL",
                "issues": [],
            }

        try:
            with inspect_mod._scope(config, readonly=True) as conn:
                parsed_columns = sqlview.probe_columns(
                    conn, entity.sql_text, entity.db_type
                )
        except AppError as exc:
            # 与物理表不同：SQL 视图保存时**必须**能连库验证。
            # 否则等于把一句没验证过的 SQL 直接交给业务查询去踩雷。
            return {
                "success": False,
                "code": exc.code or "BAD_SQL_VIEW",
                "message": exc.message,
                "issues": [],
            }

        # 解析出的列即「可读字段」；用户若手工删减过（如排除敏感列），尊重其选择
        picked = [c for c in entity.readable_columns if c in parsed_columns]
        entity.readable_columns = picked or parsed_columns

        # 用解析结果做列存在性校验（物理对象与唯一索引对 SQL 视图无意义）
        issues = validator.validate_with_schema(
            entity, [{"name": c} for c in parsed_columns], []
        )

    # 3) 物理表：列存在性 + 防重键唯一索引（三种数据库走同一套探测）
    elif config:
        try:
            with inspect_mod._scope(config, readonly=True) as conn:
                columns = DB.fetch_columns(conn, config, entity.physical_object)
                indexes = DB.fetch_unique_indexes(conn, config, entity.physical_object)
            if not columns:
                return {
                    "success": False,
                    "code": "CONFIG_INVALID",
                    "message": f"库中找不到对象「{entity.physical_object}」",
                    "issues": [],
                }
            issues = validator.validate_with_schema(entity, columns, indexes)
        except AppError as exc:
            # 连接变了（或新建）却连不上目标库 → 硬拒：切换连接的意义就是确认
            # 新库可用，连不上就去改配置，等于把接口建在一个连不通的库上。
            if strict_connection:
                return {
                    "success": False,
                    "code": conncheck.CONNECTION_UNAVAILABLE,
                    "message": (
                        f"无法连接目标连接「{entity.connection_name}」校验表结构，未保存："
                        f"{exc.message}"
                    ),
                    "issues": [
                        validator.Issue(
                            conncheck.CONNECTION_UNAVAILABLE, exc.message
                        ).to_dict()
                    ],
                }
            # 连接没变：连不上库不应阻断保存，但要明确告知"未做库校验"
            issues.append(
                validator.Issue(
                    "SCHEMA_CHECK_SKIPPED",
                    f"未能连接数据库做表结构校验：{exc.message}",
                    level="warning",
                )
            )

    if validator.has_errors(issues):
        return {
            "success": False,
            "code": "CONFIG_INVALID",
            "message": "配置校验未通过，未保存",
            "issues": [i.to_dict() for i in issues],
        }

    # 3) 强制修正项（无联合主键禁删）
    entity, _ = validator.sanitize_for_save(entity)

    # 4) 按 id 定位（id 为空则视为新增）。名称改动不再产生新记录。
    try:
        saved_id = sqlite_db.upsert_entity(entity.to_row(), entity_id=payload.id)
    except ValueError as exc:
        return {
            "success": False,
            "code": "SAVE_REJECTED",
            "message": str(exc),
            "issues": [],
        }

    STORE.reload(connection_probe=inspect_mod.probe_entity)
    result = {
        "success": True,
        "id": saved_id,
        # 回传最终名称：后端会按项目规则加前缀（如 银行 → erp_银行），
        # 前端据此把表单切到「编辑该条」，避免保存后再次保存又新建一条。
        "name": entity.name,
        "project": project,
        "message": "已保存" + (
            f"（{'、'.join(preserved)} 本次未提交，已沿用原有配置）" if preserved else ""
        ),
        "preserved_fields": preserved,
        "issues": [i.to_dict() for i in issues],
    }
    if parsed_columns:
        # 回传解析结果，前端直接刷新「可读字段」勾选，无需再查一次库
        result["parsed_columns"] = parsed_columns
        result["message"] = f"已保存，从 SQL 解析出 {len(parsed_columns)} 列"
    return result


@router.post("/entity/{name}/toggle", summary="启用/停用实体")
def toggle_entity(name: str, enabled: bool = True) -> dict:
    row = sqlite_db.get_entity_row(name)
    if not row:
        raise AppError(404, "ENTITY_NOT_FOUND", f"实体「{name}」不存在")
    sqlite_db.set_entity_enabled(int(row["id"]), enabled)
    STORE.reload(connection_probe=inspect_mod.probe_entity)
    return {"success": True, "enabled": enabled}


def _resolve_connection(connection: str | None) -> tuple[dict | None, str | None]:
    """确定要用的连接。

    规则（与产品定义一致）：

    - **API 显式指定了连接** → 只认这一个。连接不存在、被停用、无法解密
      一律**报错**，绝不悄悄换成默认连接——否则用户以为在 A 库执行，
      实际跑在了 B 库上。
    - **API 未指定连接** → 才使用「默认连接」。
      默认连接的用途仅限：新建接口时的初始值、SQL 控制台的初始选项。

    返回 (连接配置, 实际使用的连接名)。
    """
    # 注意：用 strip 前的原始值判断「有没有指定」，
    # 但纯空白视为「没指定」（前端拼参数时可能传 "  "）。
    if connection is not None and connection.strip():
        name = connection.strip()
        cfg = STORE.get_connection(name)
        if not cfg:
            raise AppError(
                404,
                "CONNECTION_NOT_FOUND",
                f"连接「{name}」不存在（显式指定了连接，不会改用默认连接）",
            )
        if cfg.get("enabled") is not None and not int(cfg.get("enabled")):
            raise AppError(
                400,
                "CONNECTION_DISABLED",
                f"连接「{name}」已停用（显式指定了连接，不会改用默认连接）",
            )
        return cfg, name

    name = sqlite_db.resolve_default_connection_name()
    return (STORE.get_connection(name) if name else None), name


def _element_label(entity: Entity) -> str:
    """比对提示里对目标对象的称呼。"""
    if entity.is_sql_view:
        return "目标连接上执行查询语句"
    return f"目标连接的表『{entity.physical_object}』"


def check_connection_switch(
    entity: Entity,
    connection_name: str,
    expected_types: dict[str, str] | None = None,
    baseline_columns: list[str] | None = None,
) -> dict:
    """切换连接前的结构判定：这个接口的配置在新连接上还成不成立。

    物理表：用新连接读列与唯一索引，按「已用列必须全部存在、表的列可以多」
    的口径比对；表不存在即判负。
    SQL 查询：用新连接执行一次 `LIMIT 0`，跑不通即判负，解析出的列再比对。

    baseline_columns：原连接上该对象当时的完整列清单。可读字段为空表示
    「全部列可读」，只靠配置里的列清单看不出范围，需要它参与比对。

    返回结构与 conncheck.compare_columns 一致，另加 connection / db_type。
    连不上库一律判负（切换连接的意义就是确认新库可用，这里不放过）。
    """
    if not entity.physical_object.strip() and not entity.is_sql_view:
        return {
            "success": True,
            "connection": connection_name,
            "db_type": None,
            **conncheck.failure("尚未填写物理对象（表名或视图名），无法校验"),
        }

    try:
        config, conn_name = _resolve_connection(connection_name)
    except AppError as exc:
        return {
            "success": True,
            "connection": connection_name,
            "db_type": None,
            **conncheck.failure(exc.message, conncheck.CONNECTION_UNAVAILABLE),
        }
    if not config:
        return {
            "success": True,
            "connection": conn_name,
            "db_type": None,
            **conncheck.failure(
                "尚未配置任何数据库连接，无法校验", conncheck.CONNECTION_UNAVAILABLE
            ),
        }

    db_type = dialect.db_type_of(config)
    base = {"success": True, "connection": conn_name, "db_type": db_type}

    # ---- SQL 查询：跑得通、列一致才保留配置 ----
    if entity.is_sql_view:
        from ..core import sqlview

        try:
            sql = sqlview.check_readonly(entity.sql_text)
            with inspect_mod._scope(config, readonly=True) as conn:
                parsed = sqlview.probe_columns(conn, sql, db_type)
        except AppError as exc:
            # SQL 视图在新连接上执行失败：与「列不一致」区分开，便于页面给出准确提示
            return {
                **base,
                **conncheck.failure(
                    f"在新连接上执行查询语句失败：{exc.message}", "SQL_FAILED"
                ),
            }
        except Exception as exc:  # noqa: BLE001 - 任何连接层异常都算「跑不通」
            return {
                **base,
                **conncheck.failure(
                    f"无法在新连接上执行查询语句：{dialect.classify_error(exc, db_type)}",
                    conncheck.CONNECTION_UNAVAILABLE,
                ),
            }
        result = conncheck.compare_columns(
            entity,
            [{"name": c} for c in parsed],
            what="新连接执行查询语句的结果",
            expected_types=expected_types,
            baseline_columns=baseline_columns,
        )
        result["sql_columns"] = parsed
        return {**base, **result}

    # ---- 物理表：表在、已用列在，才算一致 ----
    try:
        with inspect_mod._scope(config, readonly=True) as conn:
            columns = DB.fetch_columns(conn, config, entity.physical_object)
            if not columns:
                return {
                    **base,
                    **conncheck.failure(
                        f"在连接「{conn_name}」中找不到表或视图"
                        f"「{entity.physical_object}」"
                    ),
                }
            indexes = DB.fetch_unique_indexes(conn, config, entity.physical_object)
    except AppError as exc:
        return {
            **base,
            **conncheck.failure(
                f"无法连接数据库校验表结构：{exc.message}",
                conncheck.CONNECTION_UNAVAILABLE,
            ),
        }
    except Exception as exc:  # noqa: BLE001
        return {
            **base,
            **conncheck.failure(
                f"无法连接数据库校验表结构：{dialect.classify_error(exc, db_type)}",
                conncheck.CONNECTION_UNAVAILABLE,
            ),
        }

    result = conncheck.compare_columns(
        entity,
        columns,
        what=f"连接「{conn_name}」的表『{entity.physical_object}』",
        expected_types=expected_types,
        unique_indexes=indexes,
        baseline_columns=baseline_columns,
    )
    return {**base, **result}


def _entity_from_request(payload: EntityRequest) -> Entity:
    """把页面提交的配置转成 Entity（只做定位用的字段，供结构判定）。"""
    return Entity(
        name=(payload.name or "").strip() or "(未命名)",
        project=(payload.project or "").strip() or "未分类",
        physical_object=(payload.physical_object or "").strip(),
        sql_text=(payload.sql_text or "").strip() or None,
        connection_name=(payload.connection_name or "").strip(),
        identity_key=[c for c in (payload.identity_key or []) if c],
        dedup_key=[c for c in (payload.dedup_key or []) if c],
        dedup_index=payload.dedup_index or None,
        dedup_action=payload.dedup_action,
        readable_columns=[c for c in (payload.readable_columns or []) if c],
        writable_columns=[c for c in (payload.writable_columns or []) if c],
        required_columns=[c for c in (payload.required_columns or []) if c],
        default_order=(payload.default_order or "").strip() or None,
        auto_fill=payload.auto_fill or {},
        version_column=(payload.version_column or "").strip() or None,
    )


def _saved_baseline_columns(entity: Entity) -> list[str] | None:
    """原连接上该对象的完整列清单（可读字段为空时才需要）。

    可读字段为空表示「全部列可读」，只凭配置里的列清单看不出真实范围，
    要拿原连接当时的表结构补上，否则目标表少列会被判成一致。
    """
    if entity.readable_columns or entity.is_sql_view:
        return None
    config = STORE.get_connection(entity.connection_name)
    if not config:
        return None
    try:
        with inspect_mod._scope(config, readonly=True) as conn:
            columns = DB.fetch_columns(conn, config, entity.physical_object)
    except Exception:  # noqa: BLE001 - 取不到基准就退回只看配置列，不因此拒绝保存
        return None
    return [c["name"] for c in columns if c.get("name")] or None


@router.post("/entity/check-connection", summary="切换连接前的结构判定（不落库）")
def check_entity_connection(payload: ConnectionCheckRequest) -> dict:
    """判断「这份配置换到另一个连接上还成不成立」，只读不写。

    页面在两处调用：
    - 打开接口配置时：用接口已存的连接校验一次，不通过就锁定保存；
    - 连接下拉框 change 时：用候选连接再判一次，通过才解锁。

    判定口径见 app/admin/conncheck.py 模块说明。
    """
    entity = _entity_from_request(payload)
    return check_connection_switch(
        entity,
        entity.connection_name,
        payload.expected_types or {},
        payload.baseline_columns or None,
    )


@router.post("/sql/parse", summary="解析 SQL 视图：验证语句并返回列名")
def parse_sql_view(sql_text: str, connection: str = "") -> dict:
    """执行一次 `LIMIT 0`，返回这条查询会产出哪些列。

    与保存时的校验同一套逻辑，供配置页点「解析列」时即时反馈，
    不必先保存再回看结果。
    """
    from ..core import sqlview

    # 先校验语句本身：SQL 写错了应当优先提示，而不是先报"没配连接"
    sql = sqlview.check_readonly(sql_text)

    config, conn_name = _resolve_connection(connection)
    if not config:
        raise AppError(400, "CONNECTION_NOT_CONFIGURED", "尚未配置任何数据库连接")

    db_type = dialect.db_type_of(config)
    with inspect_mod._scope(config, readonly=True) as conn:
        columns = sqlview.probe_columns(conn, sql, db_type)

    return {
        "success": True,
        "connection": conn_name,
        "db_type": db_type,
        "columns": columns,
        "count": len(columns),
    }


@router.get("/sql/catalog", summary="库结构清单（供 SQL 脚本框 Tab 补全）")
def sql_catalog(connection: str = "") -> dict:
    """返回该连接下的表、视图及其列名。

    只读操作：看得到表名不等于能改数据，因此不需要「允许执行 SQL」授权。
    """
    from ..core import sqlexec

    config, conn_name = _resolve_connection(connection)
    if not config:
        raise AppError(400, "CONNECTION_NOT_CONFIGURED", "尚未配置任何数据库连接")
    result = sqlexec.catalog(config)
    result["connection"] = conn_name
    return result


@router.post("/sql/fix", summary="执行失败后让 AI 修正 SQL")
def sql_fix(payload: dict, connection: str = "") -> dict:
    """body: {question, sql, error}

    把数据库报错回传给模型，让它重写一条能跑的 SQL。
    前端在"执行失败"且这次是 AI 生成的情况下自动调用一次。
    """
    from ..core import sqlexec
    from ..services import ai as ai_service
    from ..services import nl2sql

    config, conn_name = _resolve_connection(connection)
    if not config:
        raise AppError(400, "CONNECTION_NOT_CONFIGURED", "尚未配置任何数据库连接")
    if not ai_service.is_enabled():
        raise AppError(400, "AI_DISABLED", "AI 功能已关闭（环境变量 DC_AI_DISABLED）")

    body = payload or {}
    sql = str(body.get("sql") or "").strip()
    error = str(body.get("error") or "").strip()
    if not sql or not error:
        raise AppError(400, "BAD_REQUEST", "缺少 SQL 或报错信息")

    objects = sqlexec.catalog(config).get("objects") or []
    notes = sqlite_db.list_table_notes(conn_name) if conn_name else []
    fixed = nl2sql.fix_sql(
        config,
        question=str(body.get("question") or ""),
        sql=sql,
        error_message=error,
        objects=objects,
        notes=notes,
    )
    return {"success": True, "sql": fixed}


@router.post("/sql/answer", summary="让 AI 用查询结果回答用户提问（结果行数少时用）")
def sql_answer(payload: dict, connection: str = "") -> dict:
    """body: {question, sql, columns, rows}

    把查询结果按 dataTable 形式交给 AI，让它用**自然语言**回答用户的问题。
    只用于结果行数很少的情况（前端控制 ≤12 行）——数据多了文字总结没有意义，
    不如直接看表格。
    """
    from ..services import ai as ai_service
    from ..services import nl2sql

    _config, conn_name = _resolve_connection(connection)
    if not ai_service.is_enabled():
        raise AppError(400, "AI_DISABLED", "AI 功能已关闭（环境变量 DC_AI_DISABLED）")

    body = payload or {}
    question = str(body.get("question") or "").strip()
    if not question:
        raise AppError(400, "EMPTY_QUESTION", "缺少用户提问")

    columns = [str(c) for c in (body.get("columns") or [])]
    rows = body.get("rows") or []
    if not columns:
        raise AppError(400, "EMPTY_RESULT", "没有可解读的查询结果")

    text = nl2sql.answer_with_result(
        question=question,
        sql=str(body.get("sql") or ""),
        columns=columns,
        rows=rows,
        connection_name=conn_name,
    )
    return {"success": True, "answer": text}


@router.post("/sql/generate-cloud", summary="云端兜底：用 DeepSeek 重新生成 SQL")
def sql_generate_cloud(
    question: str,
    connection: str = "",
    hint: str = "",
) -> dict:
    """本地模型拦下后调用（多步查询 / 执行报错 / 结果为空）。

    hint：**本地那一轮已经准备好的原始资料**（值映射提示词，如「长征」在 仓库 列）。
    云端直接复用这份资料，不重新扫库——保证两边信息一致，
    也避免"本地查对了、云端查错"（实测踩过：云端把「长征埃普特」整体当成厂家名）。
    """
    from ..core import sqlexec
    from ..services import ai as ai_service
    from ..services import nl2sql

    config, conn_name = _resolve_connection(connection)
    if not config:
        raise AppError(400, "CONNECTION_NOT_CONFIGURED", "尚未配置任何数据库连接")
    if not ai_service.cloud_enabled():
        raise AppError(
            400, "CLOUD_AI_DISABLED",
            "云端兜底未配置密钥（环境变量 DC_CLOUD_AI_KEY）",
        )

    cat = sqlexec.catalog(config)
    objects = cat.get("objects") or []
    routines = cat.get("routines") or []
    notes = sqlite_db.list_table_notes(conn_name) if conn_name else []
    result = nl2sql.generate_cloud(
        config, question, objects, notes=notes, hint_context=hint, routines=routines
    )
    result["connection"] = conn_name
    return result


@router.post("/sql/generate", summary="自然语言生成 SQL（本地千问，仅生成不执行）")
def sql_generate(question: str, connection: str = "") -> dict:
    from ..core import sqlexec
    from ..services import ai as ai_service
    from ..services import nl2sql

    config, conn_name = _resolve_connection(connection)
    if not config:
        raise AppError(400, "CONNECTION_NOT_CONFIGURED", "尚未配置任何数据库连接")
    if not ai_service.is_enabled():
        raise AppError(400, "AI_DISABLED", "AI 功能已关闭（环境变量 DC_AI_DISABLED）")

    cat = sqlexec.catalog(config)
    objects = cat.get("objects") or []
    # 用户勾选/写过说明的表优先参与挑选（仅自然语言取数用，不影响结构化操作）
    notes = sqlite_db.list_table_notes(conn_name) if conn_name else []
    result = nl2sql.generate(
        config, question, objects, notes=notes, routines=cat.get("routines") or []
    )
    result["connection"] = conn_name
    return result


@router.post("/sql/execute", summary="执行 SQL 脚本（需连接开启「允许执行 SQL」）")
def sql_execute(payload: dict, connection: str = "") -> dict:
    """执行任意 SQL 脚本。

    **安全闸门**：目标连接的 `allow_execute` 必须为真，否则一律 403。
    这个开关默认关闭，只在「数据库连接」页显式勾选后才生效，
    目的是让"能执行任意 SQL"这件事必须由人主动授权。
    """
    from ..core import sqlexec

    sql = (payload or {}).get("sql")
    if not isinstance(sql, str) or not sql.strip():
        raise AppError(400, "EMPTY_SQL", "请输入要执行的 SQL")

    config, conn_name = _resolve_connection(connection)
    result = sqlexec.execute_script(config, sql)
    result["connection"] = conn_name

    log.info(
        "执行 SQL：连接=%s，%s 条语句，耗时 %sms",
        conn_name,
        result["statement_count"],
        result["elapsed_ms"],
    )
    return result


@router.get("/table-notes", summary="表的收藏与说明（供自然语言取数优先匹配）")
def list_table_notes(connection: str = "") -> dict:
    """返回该连接下已收藏或已写说明的表。

    这些表在自然语言查询时会被**优先选用**——用户预先标好的"常用表/这张表是干嘛的"，
    比让模型从上百张表里猜可靠得多。仅用于自然语言取数；结构化操作照旧按接口配置走。
    """
    config, conn_name = _resolve_connection(connection)
    if not conn_name:
        raise AppError(400, "CONNECTION_NOT_CONFIGURED", "尚未配置任何数据库连接")
    return {
        "success": True,
        "connection": conn_name,
        "items": sqlite_db.list_table_notes(conn_name),
    }


@router.post("/table-notes", summary="保存某张表的收藏状态与说明")
def save_table_note(payload: dict, connection: str = "") -> dict:
    """body: {table, pinned, note}"""
    _config, conn_name = _resolve_connection(connection)
    if not conn_name:
        raise AppError(400, "CONNECTION_NOT_CONFIGURED", "尚未配置任何数据库连接")

    table = str((payload or {}).get("table") or "").strip()
    if not table:
        raise AppError(400, "BAD_TABLE", "缺少表名")
    pinned = bool((payload or {}).get("pinned"))
    note = str((payload or {}).get("note") or "").strip()
    # kind='routine' 表示这是函数/存储过程：说明只给 AI 参考，不参与定表
    kind = "routine" if str((payload or {}).get("kind") or "") == "routine" else "table"
    if len(note) > 500:
        raise AppError(400, "NOTE_TOO_LONG", "说明最多 500 字")

    sqlite_db.upsert_table_note(conn_name, table, pinned, note, object_kind=kind)
    return {"success": True, "table": table, "pinned": pinned, "note": note, "kind": kind}


@router.post("/table-notes/suggest", summary="AI 生成表的简要说明（生成后交用户修改）")
def suggest_table_note(table: str, connection: str = "") -> dict:
    """读取表的列结构与样例行，让本地千问写一句「这张表是做什么的」。

    只生成建议，不落库——回填到输入框由用户确认/修改后再保存。
    """
    from ..services import ai as ai_service
    from ..services import nl2sql as nl2sql_service

    config, conn_name = _resolve_connection(connection)
    if not config:
        raise AppError(400, "CONNECTION_NOT_CONFIGURED", "尚未配置任何数据库连接")
    if not ai_service.is_enabled():
        raise AppError(400, "AI_DISABLED", "AI 功能已关闭（环境变量 DC_AI_DISABLED）")

    table = (table or "").strip()
    if not table:
        raise AppError(400, "BAD_TABLE", "缺少表名")

    # 取最近十几行样例给 AI 参考：5 行常常看不出业务含义（尤其数据有重复/空值时），
    # 15 行能覆盖到更多取值与组合，说明质量明显更好。
    info = inspect_mod.inspect_object(config, table, top=15)
    columns = [c.get("name") for c in info.get("columns") or [] if c.get("name")]
    samples = info.get("sample") or []
    result = nl2sql_service.describe_table(table, columns, samples, conn_name)
    return {"success": True, "table": table, "note": result}


@router.post("/object/inspect", summary="预览表：列、唯一索引、样例行")
def inspect_object(physical_object: str, top: int = 20, connection: str = "") -> dict:
    config, conn_name = _resolve_connection(connection)
    result = inspect_mod.inspect_object(config, physical_object, top=top)
    return {
        "success": True,
        "connection": conn_name,
        "db_type": dialect.db_type_of(config),
        **result,
    }


@router.get("/object/list", summary="库中的表与视图清单")
def list_objects(kind: str = "all", connection: str = "") -> dict:
    """供数据浏览页使用：进入页面即可看到可浏览的数据表。

    未指定 connection 时使用默认连接；三种数据库都适用。
    """
    config, conn_name = _resolve_connection(connection)
    if not config:
        return {
            "success": True,
            "connection": conn_name,
            "db_type": None,
            "objects": [],
            "configured": [],
            "error": "尚未配置数据库连接，请先到「数据库连接」页填写",
        }
    kinds = ("U",) if kind == "table" else ("V",) if kind == "view" else ("U", "V")
    try:
        with inspect_mod._scope(config, readonly=True) as conn:
            objects = DB.fetch_objects(conn, config, kinds)
    except AppError as exc:
        return {
            "success": True,
            "connection": conn_name,
            "db_type": dialect.db_type_of(config),
            "objects": [],
            "configured": [],
            "error": exc.message,
        }

    # 已配置实体：只取「使用同一个数据库连接」的接口。
    # 不同连接下可能有同名表（如两个库都有 银行日志），不能只按表名匹配，
    # 否则会把别的库的接口错标到当前库的表上。
    configured = [
        {
            "entity": e.name,
            "physical_object": e.physical_object,
            "connection_name": e.connection_name,
            "identity_key": e.identity_key,
            "has_dedup": e.has_dedup_key,
        }
        for e in STORE.entities()
        if (e.connection_name or "default") == (conn_name or "default")
    ]

    # 默认显示：优先已配置实体（按名称归一化匹配，兼容 dbo. 前缀），
    # 否则退回库中第一个对象——保证进入页面就有内容可看。
    def _base(name: str) -> str:
        return str(name or "").split(".")[-1].lower()

    by_exact = {o["qualified"].lower(): o["qualified"] for o in objects}
    by_base = {_base(o["qualified"]): o["qualified"] for o in objects}

    default = None
    for item in configured:
        phys = str(item["physical_object"])
        default = by_exact.get(phys.lower()) or by_base.get(_base(phys))
        if default:
            break
    if not default and objects:
        default = objects[0]["qualified"]

    return {
        "success": True,
        "connection": conn_name,
        "db_type": dialect.db_type_of(config),
        "objects": objects,
        "configured": configured,
        "default": default,
    }


@router.post("/reload", summary="重载配置并重跑唯一索引核对")
def reload_config() -> dict:
    snapshot = STORE.reload(connection_probe=inspect_mod.probe_entity)
    return {
        "success": True,
        "entities": len(snapshot.entities),
        "connections": len(snapshot.connections),
        "loaded_at": snapshot.loaded_at,
        "warnings": snapshot.warnings,
    }


@router.get("/logs/data", summary="数据操作日志")
def logs_data(
    entity: str | None = None,
    action: str | None = None,
    success: bool | None = None,
    keyword: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    page: int = 1,
    page_size: int = 50,
) -> dict:
    from ..services import logs as logs_service

    result = logs_service.query_data_audit(
        entity=entity,
        action=action,
        success=success,
        keyword=keyword,
        date_from=date_from,
        date_to=date_to,
        page=page,
        page_size=page_size,
    )
    result["success"] = True
    result["entities"] = logs_service.data_audit_entities()
    return result


@router.get("/logs/config", summary="配置变更日志")
def logs_config(
    entity: str | None = None,
    keyword: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    page: int = 1,
    page_size: int = 50,
) -> dict:
    from ..services import logs as logs_service

    result = logs_service.query_config_changes(
        entity=entity,
        keyword=keyword,
        date_from=date_from,
        date_to=date_to,
        page=page,
        page_size=page_size,
    )
    result["success"] = True
    return result


@router.get("/logs/runtime", summary="服务运行日志")
def logs_runtime(
    source: str = "out",
    keyword: str | None = None,
    max_lines: int = 2000,
    page: int = 1,
    page_size: int = 100,
) -> dict:
    from ..services import logs as logs_service

    result = logs_service.query_runtime(
        source=source,
        keyword=keyword,
        max_lines=max_lines,
        page=page,
        page_size=page_size,
    )
    result["success"] = True
    return result


@router.get("/logs/export", summary="导出日志 CSV")
def logs_export(
    kind: str,
    entity: str | None = None,
    action: str | None = None,
    keyword: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    source: str = "out",
):
    from fastapi.responses import Response
    from urllib.parse import quote

    from ..services import logs as logs_service

    if kind == "runtime":
        rows = logs_service.export_rows("runtime", source=source, keyword=keyword)
    elif kind == "config":
        rows = logs_service.export_rows(
            "config", entity=entity, keyword=keyword, date_from=date_from, date_to=date_to
        )
    else:
        rows = logs_service.export_rows(
            "data", entity=entity, action=action, keyword=keyword,
            date_from=date_from, date_to=date_to,
        )

    payload = logs_service.to_csv(kind, rows)
    names = {"data": "数据操作日志", "config": "配置变更日志", "runtime": "运行日志"}
    from datetime import datetime

    filename = f"{names.get(kind, kind)}-{datetime.now():%Y%m%d-%H%M%S}.csv"
    return Response(
        content=payload,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": (
                f"attachment; filename=\"log.csv\"; "
                f"filename*=UTF-8''{quote(filename)}"
            )
        },
    )


@router.get("/state", summary="管理台首页状态")
def state() -> dict:
    snapshot = STORE.snapshot
    by_type: dict[str, int] = {}
    for row in snapshot.connections.values():
        key = dialect.db_type_of(row)
        by_type[key] = by_type.get(key, 0) + 1
    return {
        "success": True,
        "info": SETTINGS.public_info(),
        "entities": len(snapshot.entities),
        "connections": len(snapshot.connections),
        "connection_types": by_type,
        "default_connection": sqlite_db.resolve_default_connection_name(),
        "loaded_at": snapshot.loaded_at,
        "warnings": snapshot.warnings,
    }
