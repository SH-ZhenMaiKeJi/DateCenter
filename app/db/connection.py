"""统一数据库访问入口：按连接类型分发到 SQL Server / MySQL / SQLite。

业务代码只与两件事打交道：
    with DB.connection_scope(config) as conn:      # 拿一条连接
    DB.fetch_columns(conn, physical_object)        # 拿表结构

为什么需要本模块（而不是继续用 mssql.py）：
1. **连接池分侧**：三种驱动互不兼容。原先只有一个全局池（按 SQL Server
   连接串的指纹缓存），一旦接入 MySQL / SQLite，切换连接时会把另一个
   驱动的连接误发给调用方。现在按「类型 + 标识」分别缓存，互不干扰。
2. **SQLite 是文件数据库**：连接池的键是「文件真实路径」，
   文件被替换（重新上传 / 覆盖）时键自然失效，池自动重建。
3. **文件数据库由数据中心托管**：配置文件路径一律落在 sqlite_folder 下，
   连接配置里只记录**上传时命名给它的子目录**，换部署目录不用改配置。

三条纪律：
- 文件库路径必须经 ensure_within(sqlite_folder) 校验，杜绝 `..` 逃逸；
- 业务库连接一律只读打开文件库（mode=ro），避免顺带改动用户数据
  （仍可用 query_only 在连接级兜底，见 sqlite_file.py）；
- 上传文件名只取 basename，绝不使用客户端给的路径。
"""

from __future__ import annotations

import functools
import logging
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..config.settings import SETTINGS
from ..errors import AppError
from . import dialect, mssql
from .dialect import MYSQL, SQLITE, SQLSERVER

log = logging.getLogger("datacentor.db")

def _pymysql():
    """取 pymysql 模块；不可用时抛出带自助提示的错误。

    MySQL 驱动是**可选依赖**：没装不影响 SQL Server / SQLite 用户启动服务，
    只有真正要连 MySQL 时才会用到。判定与提示统一放在 dialect，
    避免各模块各写一套措辞。
    """
    ok, reason = dialect.mysql_driver_available()
    if not ok:
        raise AppError(500, "DRIVER_MISSING", dialect.mysql_driver_hint())
    import pymysql  # type: ignore

    return pymysql


# ==================================================================== 路径


_ILLEGAL_PATH_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_SAFE_SUB = re.compile(r"[^0-9A-Za-z_.-]")

# 测试/多实例部署用：显式覆盖 sqliteFolder（None 表示用 SETTINGS.sqlite_folder）
_FOLDER_OVERRIDE: Path | None = None


def set_sqlite_folder(folder: str | Path | None) -> None:
    """临时切换文件数据库根目录（测试夹具用；None 恢复为默认）。"""
    global _FOLDER_OVERRIDE
    _FOLDER_OVERRIDE = Path(folder) if folder is not None else None


def sqlite_folder() -> Path:
    """文件数据库的存放根目录（sqliteFolder）。

    环境变量 DC_SQLITE_FOLDER 可覆盖，默认 <项目根>/sqliteFolder。
    """
    if _FOLDER_OVERRIDE is not None:
        return _FOLDER_OVERRIDE
    return Path(SETTINGS.sqlite_folder)


def ensure_folder() -> Path:
    folder = sqlite_folder()
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def safe_rel_path(rel: str) -> str:
    """规范化用户给的相对子目录：拒绝绝对路径与 `..`。"""
    text = str(rel or "").replace("\\", "/").strip().strip("/")
    if not text:
        raise AppError(400, "BAD_FILE_PATH", "文件库的相对路径为空")
    for part in text.split("/"):
        if part in ("", ".", ".."):
            raise AppError(
                400,
                "BAD_FILE_PATH",
                f"文件库路径「{rel}」不合法（不允许 .. 或空段）",
                {"path": rel},
            )
        if _ILLEGAL_PATH_CHARS.search(part):
            raise AppError(
                400, "BAD_FILE_PATH", f"文件库路径「{rel}」含有非法字符", {"path": rel}
            )
    return text


def resolve_file_path(rel: str) -> Path:
    """相对子目录 → sqlite_folder 下的绝对路径（含越界校验）。"""
    folder = ensure_folder()
    clean = safe_rel_path(rel)
    target = (folder / clean).resolve()
    root = folder.resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise AppError(
            400, "BAD_FILE_PATH", f"文件库路径「{rel}」超出 sqliteFolder", {"path": rel}
        ) from exc
    return target


# 文件名（不含目录）里允许的字符：中文、字母数字、空格与常见符号。
# 不用 safe_rel_path 那套白名单——那是给「目录名」用的，
# 用户填的库名（如「客户台账.db」）不该被拒。
_ILLEGAL_NAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def safe_file_name(rel: str) -> str:
    """把用户给的路径收敛成 sqliteFolder 下的相对文件路径。

    与 safe_rel_path 的区别：这一版面向**用户填写的文件名**，规则是
    「只要文件名，目录一律丢掉」，而不是报错：

    - 只处理最后一段：``D:\\data\\erp.db`` → ``erp.db``，
      ``../../etc/x.db`` → ``x.db``，``foo/bar/baz.db`` → ``baz.db``；
    - 不许出现 Windows 文件名非法字符；
    - 没有后缀时按约定补 ``.db``；后缀必须是 ``SQLITE_SUFFIXES`` 之一。
    """
    text = str(rel or "").replace("\\", "/").strip().strip('"').strip("'")
    base = text.rsplit("/", 1)[-1].strip()
    if not base or base in (".", ".."):
        raise AppError(400, "BAD_FILE_NAME", "请填写数据库文件名，例如 客户台账.db")
    if _ILLEGAL_NAME_CHARS.search(base):
        raise AppError(
            400,
            "BAD_FILE_NAME",
            f"文件名「{base}」含有非法字符（不允许 \\ / : * ? \" < > |）",
            {"file_name": base},
        )
    suffix = Path(base).suffix.lower()
    if not suffix:
        base = f"{base}.db"
    elif suffix not in dialect.SQLITE_SUFFIXES:
        raise AppError(
            400,
            "BAD_FILE_NAME",
            f"文件名「{base}」后缀不支持，请用 "
            f"{'、'.join(dialect.SQLITE_SUFFIXES)} 之一（可留空，默认 .db）",
            {"file_name": base, "allowed": list(dialect.SQLITE_SUFFIXES)},
        )
    return base


def upload_folder_name(client_ip: str, stamp: str) -> str:
    """上传目录名：`机器IP+yyMMddhhmmss` 命名，IP 里的 `.` 用 `_` 替代。

    例：客户端 10.0.0.5、时间 2026-01-01 12:00:00
        → 10_0_0_5+260101120000
    只保留字母数字与 `+_.-`，避免路径分隔符被 IP 头带进来。
    """
    ip = str(client_ip or "").strip() or "unknown"
    ip = ip.replace(".", "_")
    ip = _SAFE_SUB.sub("_", ip).strip("_") or "unknown"
    safe_stamp = _SAFE_SUB.sub("", str(stamp or "")) or time.strftime("%y%m%d%H%M%S")
    return f"{ip}+{safe_stamp}"


def client_ip(request: Any) -> str:
    """取真实客户端 IP：优先反向代理头，其次 socket 对端地址。"""
    if request is None:
        return ""
    headers = getattr(request, "headers", None) or {}
    forwarded = headers.get("x-forwarded-for") or headers.get("x-real-ip") or ""
    candidates = [p.strip() for p in str(forwarded).split(",") if p.strip()]
    client = getattr(request, "client", None)
    if client is not None and getattr(client, "host", None):
        candidates.append(str(client.host))
    for item in candidates:
        if item and item not in ("unknown", "-"):
            return item
    return ""


@dataclass
class UploadedFile:
    """一次上传的落盘结果。数据中心记录的就是这里的原始路径。"""

    original_path: str      # 客户端上传时的原始路径（用户机器上的路径）
    original_name: str      # 原始文件名
    folder_rel: str         # sqliteFolder 下的子目录（即归属目录）
    file_rel: str           # sqliteFolder 下的相对文件路径
    file_path: Path         # 绝对路径
    size: int


def new_upload_dir(ip: str, stamp: str | None = None) -> tuple[str, Path]:
    """创建本轮上传的归属目录，返回 (相对名, 绝对路径)，同名自动加序号。

    命名严格按「ip+yyMMddhhmmss」，只有同秒重复上传才追加 `_2`、`_3`…
    """
    folder = ensure_folder()
    base = upload_folder_name(ip, stamp or time.strftime("%y%m%d%H%M%S"))
    name = base
    index = 2
    while (folder / name).exists():
        name = f"{base}_{index}"
        index += 1
        if index > 999:
            raise AppError(500, "UPLOAD_DIR_FAILED", "无法生成可用的上传目录名")
    path = folder / name
    path.mkdir(parents=True, exist_ok=False)
    return name, path


def save_upload(
    source: Any,
    stored_name: str | None,
    dest_dir: str | Path,
    max_bytes: int | None = None,
    allowed_suffixes: tuple[str, ...] | None = None,
    original_path: str | None = None,
) -> UploadedFile:
    """把上传的文件写到 dest_dir，返回落盘信息。

    - source 是 Starlette 的 UploadFile：它有 ``.file``（可能是磁盘上的
      临时文件，也可能是内存里的 BytesIO），**没有** ``.path`` 属性，
      所以这里根本地「读出来再写」，两种形态都适用；
    - original_path 是客户端给出的**原始路径**（用户机器上的路径），
      按原样记录，仅作记录、不参与拼路径；
    - 落盘文件名只取 basename，并限制后缀；
    - 复制后核对大小，大小不符视为上传中断，删掉半截文件。
    """
    payload = _read_upload_bytes(source)
    upload_name = str(getattr(source, "filename", "") or "").replace("\\", "/")
    original_name = Path(upload_name).name or "database.db"
    recorded_original = (original_path or "").strip().replace("\\", "/")

    suffix_to = Path(stored_name or "").suffix.lower()
    suffix_from = Path(original_name).suffix.lower()
    suffix_orig = Path(recorded_original).suffix.lower()
    effective_suffix = suffix_to or suffix_from or suffix_orig
    if allowed_suffixes and effective_suffix not in allowed_suffixes:
        raise AppError(
            400,
            "BAD_FILE_TYPE",
            f"不支持的文件类型「{effective_suffix or '无后缀'}」，"
            f"允许：{'、'.join(allowed_suffixes)}",
            {"filename": original_name},
        )

    size = len(payload)
    limit = max_bytes if max_bytes is not None else SETTINGS.upload_max_bytes
    if limit and size > limit:
        raise AppError(
            400,
            "FILE_TOO_LARGE",
            f"文件超过 {limit // (1024 * 1024)} MB 上限",
            {"size": size, "limit": limit},
        )
    if not payload:
        raise AppError(400, "FILE_EMPTY", f"文件「{original_name}」是空的")

    target_dir = Path(dest_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    final_name = Path(stored_name or original_name).name
    if not Path(final_name).suffix and effective_suffix:
        final_name += effective_suffix
    target = target_dir / final_name

    try:
        with open(target, "wb") as out:
            out.write(payload)
    except OSError as exc:
        raise AppError(500, "UPLOAD_FAILED", f"保存文件失败：{exc}") from exc

    copied = target.stat().st_size if target.exists() else 0
    if copied != size:
        try:
            target.unlink()
        except OSError:
            pass
        raise AppError(
            500,
            "UPLOAD_INCOMPLETE",
            f"文件写入不完整（{copied}/{size} 字节），请重新上传",
        )

    return UploadedFile(
        original_path=recorded_original or original_name,
        original_name=original_name,
        folder_rel=target_dir.name,
        file_rel=str(target.relative_to(ensure_folder())).replace("\\", "/"),
        file_path=target,
        size=copied,
    )


def _read_upload_bytes(source: Any) -> bytes:
    """从 UploadFile 或路径读全部字节（上传文件通常只有几 MB，完整读入最省事）。"""
    fileobj = getattr(source, "file", None)
    if fileobj is not None:
        try:
            fileobj.seek(0)
        except (AttributeError, OSError):
            pass
        data = fileobj.read()
        return bytes(data) if isinstance(data, (bytes, bytearray)) else str(data).encode()
    path = getattr(source, "path", None)
    if path:
        return Path(path).read_bytes()
    raise AppError(400, "FILE_REQUIRED", "没有收到上传文件")


# ==================================================================== 连接池


_pool_lock = threading.Lock()
_pool_states: dict[tuple, dict[str, Any]] = {}


def _sqlserver_fingerprint(config: dict) -> tuple:
    return (
        SQLSERVER,
        config.get("driver"),
        config.get("server"),
        config.get("port"),
        config.get("database"),
        config.get("username"),
        config.get("password_enc"),
        str(mssql._coerce_options(config.get("options"))),
    )


def _mysql_fingerprint(config: dict) -> tuple:
    return (
        MYSQL,
        config.get("server"),
        config.get("port"),
        config.get("database"),
        config.get("username"),
        config.get("password_enc"),
        str(sorted(mssql._coerce_options(config.get("options")).items())),
    )


def _sqlite_fingerprint(config: dict) -> tuple:
    """文件库的池键用**绝对路径**：文件被替换后 mtime/大小变了即重建。"""
    path = resolve_file_path(config.get("db_file_path") or "")
    stat = path.stat() if path.exists() else None
    return (
        SQLITE,
        str(path),
        stat.st_mtime_ns if stat else None,
        stat.st_size if stat else None,
    )


def _fingerprint(config: dict) -> tuple:
    db_type = dialect.db_type_of(config)
    if db_type == MYSQL:
        return _mysql_fingerprint(config)
    if db_type == SQLITE:
        return _sqlite_fingerprint(config)
    return _sqlserver_fingerprint(config)


def _check_enabled(config: dict) -> None:
    if not config.get("enabled", 1):
        raise AppError(400, "CONNECTION_DISABLED", f"连接「{config['name']}」已停用")


def _pool_for(config: dict):
    """取（必要时创建）该连接的池。"""
    key = _fingerprint(config)
    owner = (dialect.db_type_of(config), str(config.get("name") or ""))
    with _pool_lock:
        state = _pool_states.get(key)
        if state is not None and state.get("pool") is not None:
            return state["pool"]

        db_type = key[0]
        if db_type == SQLSERVER:
            pool = mssql.build_pool(config)
        elif db_type == MYSQL:
            pool = _build_mysql_pool(config)
        else:
            pool = _build_sqlite_pool(config)

        # 同一个连接换了参数：旧池作废，避免内存里堆着废弃连接。
        # 只清理「同类型 + 同连接名」的旧键，绝不能误伤别的连接。
        for old_key, old_state in list(_pool_states.items()):
            if old_state.get("owner") == owner and old_key != key:
                _close_pool(old_state.get("pool"))
                _pool_states.pop(old_key, None)

        _pool_states[key] = {"pool": pool, "created": time.time(), "owner": owner}
        return pool


def _close_pool(pool) -> None:
    if pool is None:
        return
    try:
        pool.close()
    except Exception:  # noqa: BLE001 - 关闭失败不影响后续重建
        pass


def _build_mysql_pool(config: dict):
    pymysql = _pymysql()
    from dbutils.pooled_db import PooledDB

    from ..config.crypto import decrypt_password

    try:
        password = decrypt_password(config.get("password_enc") or "")
    except Exception as exc:  # noqa: BLE001
        raise AppError(500, "PASSWORD_DECRYPT_FAILED", f"连接密码无法解密：{exc}") from exc

    options = mssql._coerce_options(config.get("options"))
    kwargs: dict[str, Any] = {
        "host": config.get("server") or "127.0.0.1",
        "port": int(config.get("port") or 3306),
        "user": config.get("username") or "root",
        "password": password,
        "database": config.get("database") or None,
        "charset": options.get("charset") or "utf8mb4",
        "connect_timeout": SETTINGS.connect_timeout,
        "read_timeout": SETTINGS.command_timeout,
        "autocommit": False,
    }
    if "ssl" in options and options["ssl"].lower() not in ("0", "false", ""):
        kwargs["ssl"] = {}

    creator = functools.partial(pymysql.connect, **kwargs)
    for attr in (
        "Error",
        "InterfaceError",
        "DatabaseError",
        "DataError",
        "OperationalError",
        "IntegrityError",
        "InternalError",
        "ProgrammingError",
        "NotSupportedError",
    ):
        if hasattr(pymysql, attr):
            setattr(creator, attr, getattr(pymysql, attr))
    creator.threadsafety = getattr(pymysql, "threadsafety", 1)
    creator.paramstyle = "pyformat"  # PooledDB 映射回 `%s`，pymysql 接受

    try:
        return PooledDB(
            creator=creator,
            maxconnections=10,
            mincached=0,
            maxcached=4,
            blocking=True,
            ping=1,
        )
    except Exception as exc:  # noqa: BLE001
        raise AppError(
            500, "DB_ERROR", f"MySQL 连接池创建失败：{dialect.classify_error(exc, MYSQL)}"
        ) from exc


# MySQL 驱动用 `%s` 占位，而 pyodbc 与 sqlite3 只认 `?`。业务 SQL 统一写 `?`，
# 只有 MySQL 在执行前需要换成 `%s`（并把它原有的 `%` 双写，避免被当成格式符）。


def mysql_placeholder_sql(sql: str) -> str:
    """把 `?` 占位符转成 pymysql 认的 `%s`（其余 `%` 一律双写）。"""
    out: list[str] = []
    for ch in sql:
        if ch == "?":
            out.append("%s")
        elif ch == "%":
            out.append("%%")
        else:
            out.append(ch)
    return "".join(out)


def _build_sqlite_pool(config: dict):
    """文件库连接池。sqlite3 连接不能跨线程共享，池里每次取出的都是新连接。"""
    from dbutils.pooled_db import PooledDB

    from . import sqlite_file

    path = sqlite_file.existing_file(config.get("db_file_path") or "")
    creator = functools.partial(sqlite_file.connect, path, autocommit=True)
    for attr in (
        "Error",
        "Warning",
        "InterfaceError",
        "DatabaseError",
        "DataError",
        "OperationalError",
        "IntegrityError",
        "InternalError",
        "ProgrammingError",
        "NotSupportedError",
    ):
        if hasattr(__import__("sqlite3"), attr):
            setattr(creator, attr, getattr(__import__("sqlite3"), attr))
    creator.threadsafety = 1
    creator.paramstyle = "qmark"
    try:
        return PooledDB(
            creator=creator,
            maxconnections=5,
            mincached=0,
            maxcached=2,
            blocking=True,
            ping=1,
        )
    except Exception as exc:  # noqa: BLE001
        raise AppError(
            500, "DB_ERROR", f"SQLite 连接池创建失败：{dialect.classify_error(exc, SQLITE)}"
        ) from exc


def reset_pool() -> None:
    """连接配置变更后销毁全部池（三种类型一起清）。"""
    with _pool_lock:
        states = list(_pool_states.values())
        _pool_states.clear()
    for state in states:
        _close_pool(state.get("pool"))


class connection_scope:
    """with 取连接，退出时归还。连接类型由配置里的 db_type 决定。"""

    def __init__(self, config: dict | None) -> None:
        self._config = config
        self.conn = None
        self.db_type = dialect.db_type_of(config)

    def __enter__(self):
        config = self._config
        if not config:
            raise AppError(
                400,
                "CONNECTION_NOT_CONFIGURED",
                "尚未配置数据库连接，请先到「数据库连接」页配置",
            )
        name = config.get("name") or ""
        _check_enabled(config)
        if self.db_type == MYSQL:
            _pymysql()  # 缺驱动时在这里就给出带安装命令的提示
        pool = _pool_for(config)
        try:
            self.conn = pool.connection()
        except Exception as exc:  # noqa: BLE001
            raise AppError(
                500,
                "DB_ERROR",
                f"获取数据库连接失败：{dialect.classify_error(exc, self.db_type)}",
            ) from exc
        return self.conn

    def __exit__(self, exc_type, exc, tb) -> None:
        conn, self.conn = self.conn, None
        if conn is None:
            return
        try:
            if exc_type is not None:
                conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def sql_text(sql: str, db_type: str) -> str:
    """执行前按驱动改写占位符：只有 MySQL 需要把 `?` 换成 `%s`。"""
    if db_type == MYSQL:
        return mysql_placeholder_sql(sql)
    return sql


# ==================================================================== 表结构探测


def fetch_objects(conn, config: dict | None, kinds: tuple[str, ...] = ("U", "V")) -> list[dict]:
    db_type = dialect.db_type_of(config)
    if db_type == MYSQL:
        from . import mysql

        return mysql.fetch_objects(conn, kinds)
    if db_type == SQLITE:
        from . import sqlite_file

        return sqlite_file.fetch_objects(conn, kinds)
    return mssql.fetch_objects(conn, kinds)


def fetch_columns(conn, config: dict | None, physical_object: str) -> list[dict]:
    db_type = dialect.db_type_of(config)
    if db_type == MYSQL:
        from . import mysql

        return mysql.fetch_columns(conn, physical_object)
    if db_type == SQLITE:
        from . import sqlite_file

        return sqlite_file.fetch_columns(conn, physical_object)
    return mssql.fetch_columns(conn, physical_object)


def fetch_unique_indexes(conn, config: dict | None, physical_object: str) -> list[dict]:
    db_type = dialect.db_type_of(config)
    if db_type == MYSQL:
        from . import mysql

        return mysql.fetch_unique_indexes(conn, physical_object)
    if db_type == SQLITE:
        from . import sqlite_file

        return sqlite_file.fetch_unique_indexes(conn, physical_object)
    return mssql.fetch_unique_indexes(conn, physical_object)


def fetch_sample_rows(
    conn, config: dict | None, physical_object: str, columns: list[str] | None, top: int = 20
) -> list[dict]:
    db_type = dialect.db_type_of(config)
    if db_type == MYSQL:
        from . import mysql

        return mysql.fetch_sample_rows(conn, physical_object, columns, top)
    if db_type == SQLITE:
        from . import sqlite_file

        return sqlite_file.fetch_sample_rows(conn, physical_object, columns, top)
    return mssql.fetch_sample_rows(conn, physical_object, columns, top)


def estimate_row_count(conn, config: dict | None, physical_object: str) -> int | None:
    db_type = dialect.db_type_of(config)
    if db_type == MYSQL:
        from . import mysql

        return mysql.estimate_row_count(conn, physical_object)
    if db_type == SQLITE:
        from . import sqlite_file

        return sqlite_file.estimate_row_count(conn, physical_object)
    return mssql.estimate_row_count(conn, physical_object)


# ==================================================================== 测试连接


def test_connection(config: dict) -> dict:
    """独立短连接测试，不经业务池。

    返回 {ok, version?, error?, kind?, elapsed_ms?, ...}
    文件库额外返回 file_path / file_size / tables，便于页面直接确认。
    """
    if not config:
        return {"ok": False, "error": "未配置连接", "kind": "config"}
    db_type = dialect.db_type_of(config)
    started = time.time()

    if db_type == SQLITE:
        from . import sqlite_file

        result = sqlite_file.test_connection(config)
        result.setdefault("elapsed_ms", int((time.time() - started) * 1000))
        return result
    if db_type == MYSQL:
        from . import mysql

        result = mysql.test_connection(config)
        result.setdefault("elapsed_ms", int((time.time() - started) * 1000))
        return result
    return mssql.test_connection(config)


def connection_summary(config: dict) -> dict:
    """给页面看的连接摘要信息（不含密码）。"""
    db_type = dialect.db_type_of(config)
    info = {
        "db_type": db_type,
        "db_type_label": dialect.DB_TYPE_LABELS.get(db_type, db_type),
        "db_file_path": config.get("db_file_path") or None,
    }
    if db_type == SQLITE and config.get("db_file_path"):
        try:
            path = resolve_file_path(config["db_file_path"])
            info["db_file_abs"] = str(path)
            info["db_file_exists"] = path.exists()
            info["db_file_size"] = path.stat().st_size if path.exists() else None
            info["db_file_dir"] = str(path.parent)
        except AppError as exc:
            info["db_file_exists"] = False
            info["db_file_error"] = exc.message
    return info


# 便于类型标注


__all__ = [
    "connection_scope",
    "test_connection",
    "reset_pool",
    "fetch_objects",
    "fetch_columns",
    "fetch_unique_indexes",
    "fetch_sample_rows",
    "estimate_row_count",
    "sqlite_folder",
    "set_sqlite_folder",
    "resolve_file_path",
    "upload_folder_name",
    "new_upload_dir",
    "save_upload",
    "client_ip",
    "connection_summary",
    "sql_text",
    "mysql_placeholder_sql",
]
