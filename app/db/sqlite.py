"""SQLite：配置库与审计库（同一文件）。

设计见方案 8.6：
- WAL + busy_timeout；
- 每线程一个连接（sqlite3 连接不可跨线程共享）。

注意：本模块是**数据中心自己的配置库**（data/data_entity.db），与业务侧
「用户上传的 SQLite 文件数据库」是两回事。后者见 db/sqlite_file.py。

v4：连接配置支持三种数据库（sqlserver / mysql / sqlite），
新增列 db_type、db_file_path、original_path，老库自动迁移。
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

SCHEMA_VERSION = "4"

_DDL = [
    """
    CREATE TABLE IF NOT EXISTS data_connection (
        id                INTEGER PRIMARY KEY AUTOINCREMENT,
        name              TEXT NOT NULL UNIQUE,
        db_type           TEXT NOT NULL DEFAULT 'sqlserver',
        driver            TEXT NOT NULL DEFAULT '',
        server            TEXT NOT NULL DEFAULT '',
        port              INTEGER,
        database          TEXT NOT NULL DEFAULT '',
        username          TEXT NOT NULL DEFAULT '',
        password_enc      TEXT NOT NULL DEFAULT '',
        password_key_env  TEXT NOT NULL DEFAULT 'DC_SECRET_KEY',
        options           TEXT,
        db_file_path      TEXT,
        original_path     TEXT,
        allow_execute     INTEGER NOT NULL DEFAULT 0,
        enabled           INTEGER NOT NULL DEFAULT 1,
        last_test_at      TEXT,
        last_test_ok      INTEGER,
        created_at        TEXT NOT NULL DEFAULT (datetime('now')),
        updated_at        TEXT NOT NULL DEFAULT (datetime('now'))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS data_entity (
        id                INTEGER PRIMARY KEY AUTOINCREMENT,
        name              TEXT NOT NULL UNIQUE,
        project           TEXT NOT NULL DEFAULT '未分类',
        module            TEXT DEFAULT '',
        connection_name   TEXT NOT NULL DEFAULT 'default',
        physical_object   TEXT NOT NULL,
        sql_text          TEXT,
        identity_key      TEXT,
        dedup_key         TEXT,
        dedup_index       TEXT,
        dedup_action      TEXT NOT NULL DEFAULT '拒绝',
        allow_query       INTEGER NOT NULL DEFAULT 1,
        allow_save        INTEGER NOT NULL DEFAULT 0,
        allow_delete      INTEGER NOT NULL DEFAULT 0,
        readable_columns  TEXT,
        writable_columns  TEXT,
        required_columns  TEXT,
        default_order     TEXT,
        auto_fill         TEXT,
        version_column    TEXT,
        enabled           INTEGER NOT NULL DEFAULT 1,
        description       TEXT,
        created_at        TEXT NOT NULL DEFAULT (datetime('now')),
        updated_at        TEXT NOT NULL DEFAULT (datetime('now'))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS data_audit (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        ts         TEXT NOT NULL,
        entity     TEXT NOT NULL,
        action     TEXT NOT NULL,
        primitive  TEXT,
        key_value  TEXT,
        changes    TEXT,
        source     TEXT,
        success    INTEGER NOT NULL,
        error      TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS meta (
        key   TEXT PRIMARY KEY,
        value TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS data_layer_project (
        name       TEXT PRIMARY KEY,
        created_at TEXT NOT NULL DEFAULT (datetime('now'))
    )
    """,
    # 表收藏与说明：供自然语言取数时优先挑选相关表。
    # 只有「收藏」或「写了说明」的表才参与优先匹配——
    # 用户预先告诉系统"这些表是常用的/这张表是干什么的"，
    # 比让模型从上百张表里猜要准得多。
    """
    CREATE TABLE IF NOT EXISTS table_note (
        connection_name TEXT NOT NULL,
        table_name      TEXT NOT NULL,
        pinned          INTEGER NOT NULL DEFAULT 0,
        note            TEXT DEFAULT '',
        updated_at      TEXT NOT NULL DEFAULT (datetime('now')),
        PRIMARY KEY (connection_name, table_name)
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_entity_name ON data_entity(name)",
    "CREATE INDEX IF NOT EXISTS idx_entity_module ON data_entity(module)",
    "CREATE INDEX IF NOT EXISTS idx_audit_ts ON data_audit(ts DESC)",
    "CREATE INDEX IF NOT EXISTS idx_audit_entity ON data_audit(entity, ts DESC)",
]

_META_SEED = {
    "schema_version": SCHEMA_VERSION,
    "batch_limit": "1000",
}

_thread_local = threading.local()
_db_path: Path | None = None


def _migrate_schema(conn: sqlite3.Connection) -> None:
    """对已有库做增量迁移（幂等）。

    v3.1：readonly_columns（只读字段）→ required_columns（不可为空字段）。
    旧列保留在库里不再使用，新列通过 ADD COLUMN 补上，避免破坏既有数据。

    v3.2：新增 project（项目）。未设置项目的历史数据统一归入「未分类」。
    module 保留，用于维护项目内的业务区块。

    v4：连接支持 SQL Server / MySQL / SQLite 三种。
    - db_type：老配置一律回填 'sqlserver'（升级前只有 SQL Server）；
    - db_file_path：文件数据库在 sqliteFolder 下的相对子目录；
    - original_path：用户机器上的原始文件路径，仅作记录。
    """
    _migrate_entity(conn)
    _migrate_connection(conn)
    _migrate_note(conn)


def _migrate_connection(conn: sqlite3.Connection) -> None:
    """data_connection 的结构迁移：老库补上多数据库相关列。"""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(data_connection)")}
    if not cols:
        return  # 新库由 _DDL 建好，无需迁移
    if "db_type" not in cols:
        conn.execute(
            "ALTER TABLE data_connection ADD COLUMN db_type TEXT NOT NULL DEFAULT 'sqlserver'"
        )
    if "db_file_path" not in cols:
        conn.execute("ALTER TABLE data_connection ADD COLUMN db_file_path TEXT")
    if "original_path" not in cols:
        conn.execute("ALTER TABLE data_connection ADD COLUMN original_path TEXT")
    if "allow_execute" not in cols:
        # 是否允许经本服务执行任意 SQL。默认关闭，仅开发阶段由用户显式开启。
        conn.execute(
            "ALTER TABLE data_connection ADD COLUMN allow_execute INTEGER NOT NULL DEFAULT 0"
        )
    # 历史记录里 db_type 为空的（极少见，例如人工插过数据）统一按 SQL Server 处理
    conn.execute(
        "UPDATE data_connection SET db_type='sqlserver' WHERE db_type IS NULL OR db_type=''"
    )


def _migrate_note(conn: sqlite3.Connection) -> None:
    """table_note 的结构迁移：补上 object_kind。

    object_kind 区分「表/视图」与「函数/存储过程」：
    - 表/视图的说明参与自然语言取数的**定表**；
    - 函数/存储过程的说明只作为「有这个例程可用」的线索交给 AI，
      **不参与定表**（函数不能 FROM，混进去会选错表）。
    历史数据都是表，默认填 'table'。
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(table_note)")}
    if not cols:
        return  # 新库由 _DDL 建好
    if "object_kind" not in cols:
        conn.execute("ALTER TABLE table_note ADD COLUMN object_kind TEXT DEFAULT 'table'")
    conn.execute("UPDATE table_note SET object_kind='table' WHERE object_kind IS NULL OR object_kind=''")


def _migrate_entity(conn: sqlite3.Connection) -> None:
    cols = {row[1] for row in conn.execute("PRAGMA table_info(data_entity)")}
    if "required_columns" not in cols:
        conn.execute("ALTER TABLE data_entity ADD COLUMN required_columns TEXT")
    if "project" not in cols:
        conn.execute(
            "ALTER TABLE data_entity ADD COLUMN project TEXT NOT NULL DEFAULT '未分类'"
        )
        # 历史数据一律归入未分类（不按 module 推断，避免凭空制造项目）
        conn.execute("UPDATE data_entity SET project='未分类' WHERE project IS NULL OR project=''")
    if "sql_text" not in cols:
        # SQL 视图：存一句 SELECT，查询时当成一张只读的临时表。
        # 为空表示普通物理表（physical_object 生效）；两者可同时保留，切换方便。
        conn.execute("ALTER TABLE data_entity ADD COLUMN sql_text TEXT")

    _relax_module_not_null(conn)


def _relax_module_not_null(conn: sqlite3.Connection) -> None:
    """把 module 的 NOT NULL 去掉（它只是分类标签，允许为空）。

    SQLite 不支持直接修改列约束，只能「建新表 → 拷数据 → 换名」。
    本函数幂等：列已允许为空时直接返回。
    """
    info = list(conn.execute("PRAGMA table_info(data_entity)"))
    module_col = next((r for r in info if r[1] == "module"), None)
    if module_col is None or module_col[3] == 0:
        return  # 已是可空

    col_defs = []
    col_names = []
    for row in info:
        cid, name, ctype, notnull, dflt, pk = row[0], row[1], row[2], row[3], row[4], row[5]
        col_names.append(name)
        if pk:
            piece = f"{name} INTEGER PRIMARY KEY AUTOINCREMENT"
        else:
            piece = f"{name} {ctype}"
            if name == "module":
                piece += " DEFAULT ''"      # 去掉 NOT NULL
            elif notnull:
                piece += " NOT NULL"
            if dflt is not None:
                # PRAGMA 返回的默认值已剥掉外层括号，函数式默认值（如 datetime('now')）
                # 必须再包一层括号，否则会生成非法的 DEFAULT datetime('now')。
                piece += f" DEFAULT ({dflt})"
        col_defs.append(piece)

    conn.execute("PRAGMA foreign_keys=OFF")
    body = ",\n    ".join(col_defs)
    create_sql = "CREATE TABLE data_entity__new (\n    " + body + "\n)"
    conn.execute(create_sql)
    cols = ", ".join(col_names)
    conn.execute(
        "INSERT INTO data_entity__new (" + cols + ") SELECT " + cols + " FROM data_entity"
    )
    conn.execute("DROP TABLE data_entity")
    conn.execute("ALTER TABLE data_entity__new RENAME TO data_entity")
    # 重建索引（DROP TABLE 时索引一并丢失）
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_entity_name ON data_entity(name)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_entity_module ON data_entity(module)")
    conn.execute("PRAGMA foreign_keys=ON")


def init_db(path: Path) -> None:
    """建库建表 + 写入 meta。可重复调用（幂等）。"""
    global _db_path
    _db_path = Path(path)
    _db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(_db_path)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        for sql in _DDL:
            conn.execute(sql)
        _migrate_schema(conn)
        for key, value in _META_SEED.items():
            conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO NOTHING",
                (key, value),
            )
        conn.commit()
    finally:
        conn.close()


def db_path() -> Path:
    if _db_path is None:
        raise RuntimeError("SQLite 尚未初始化，请先调用 init_db()")
    return _db_path


def get_conn() -> sqlite3.Connection:
    """取当前线程的连接（每线程一个）。"""
    path = str(db_path())
    conn = getattr(_thread_local, "conn", None)
    if conn is not None and getattr(_thread_local, "path", None) == path:
        return conn
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    _thread_local.conn = conn
    _thread_local.path = path
    return conn


def reset_thread_conn() -> None:
    """测试用：关闭并丢弃当前线程连接。"""
    conn = getattr(_thread_local, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except sqlite3.Error:
            pass
    _thread_local.conn = None
    _thread_local.path = None


def get_meta(key: str, default: str | None = None) -> str | None:
    row = get_conn().execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(key: str, value: str) -> None:
    conn = get_conn()
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
    conn.commit()


# ---- data_connection ----


def list_connections() -> list[dict]:
    rows = get_conn().execute(
        "SELECT * FROM data_connection ORDER BY name"
    ).fetchall()
    return [dict(row) for row in rows]


def get_connection(name: str = "default") -> dict | None:
    row = get_conn().execute(
        "SELECT * FROM data_connection WHERE name=?", (name,)
    ).fetchone()
    return dict(row) if row else None


def upsert_connection(payload: dict, original_name: str | None = None) -> None:
    """保存连接。

    original_name：改名前使用的原名称。传了它表示「按原名称定位后改名」，
    否则按 payload['name'] 匹配。
    """
    conn = get_conn()
    lookup = original_name or payload["name"]
    exists = conn.execute(
        "SELECT id, name FROM data_connection WHERE name=?", (lookup,)
    ).fetchone()

    if exists:
        # 改名时校验新名称未被占用
        if payload["name"] != exists["name"]:
            dup = conn.execute(
                "SELECT id FROM data_connection WHERE name=? AND id<>?",
                (payload["name"], exists["id"]),
            ).fetchone()
            if dup is not None:
                raise ValueError(f"连接名「{payload['name']}」已存在")
        cols = list(payload)
        assignments = ", ".join(f"{c}=?" for c in cols)
        conn.execute(
            f"UPDATE data_connection SET {assignments}, updated_at=datetime('now') "
            f"WHERE id=?",
            [payload[c] for c in cols] + [exists["id"]],
        )
    else:
        dup = conn.execute(
            "SELECT id FROM data_connection WHERE name=?", (payload["name"],)
        ).fetchone()
        if dup is not None:
            raise ValueError(f"连接名「{payload['name']}」已存在")
        cols = list(payload)
        placeholders = ", ".join("?" for _ in cols)
        conn.execute(
            f"INSERT INTO data_connection({', '.join(cols)}) VALUES({placeholders})",
            [payload[c] for c in cols],
        )
    conn.commit()


def delete_connection(name: str) -> int:
    """删除连接配置。调用方需先确认没有实体引用它。"""
    conn = get_conn()
    cur = conn.execute("DELETE FROM data_connection WHERE name=?", (name,))
    conn.commit()
    return cur.rowcount


def set_connection_enabled(name: str, enabled: bool) -> int:
    conn = get_conn()
    cur = conn.execute(
        "UPDATE data_connection SET enabled=?, updated_at=datetime('now') WHERE name=?",
        (1 if enabled else 0, name),
    )
    conn.commit()
    return cur.rowcount


def set_connection_allow_execute(name: str, allow: bool) -> int:
    """开关连接级的「允许执行 SQL」授权（默认关闭）。"""
    conn = get_conn()
    cur = conn.execute(
        "UPDATE data_connection SET allow_execute=?, updated_at=datetime('now') "
        "WHERE name=?",
        (1 if allow else 0, name),
    )
    conn.commit()
    return cur.rowcount


def entities_using_connection(name: str) -> list[str]:
    """列出引用了该连接的实体名。"""
    rows = get_conn().execute(
        "SELECT name FROM data_entity WHERE connection_name=?", (name,)
    ).fetchall()
    return [row["name"] for row in rows]


def count_connection_files(db_file_path: str) -> int:
    """有多少连接指向同一个相对子目录（同一批上传文件）。

    用于删除连接时判断是否还有同伴共用一个文件，避免误删别人的数据文件。
    """
    if not db_file_path:
        return 0
    row = get_conn().execute(
        "SELECT COUNT(*) AS n FROM data_connection WHERE db_file_path=?",
        (db_file_path,),
    ).fetchone()
    return int(row["n"] if row else 0)


def list_connections_by_type(db_type: str) -> list[dict]:
    rows = get_conn().execute(
        "SELECT * FROM data_connection WHERE db_type=? ORDER BY name", (db_type,)
    ).fetchall()
    return [dict(row) for row in rows]


def set_entities_connection(names: list[str], connection_name: str) -> int:
    """把若干实体的连接批量改为指定连接（批量热插拔切换）。"""
    if not names:
        return 0
    conn = get_conn()
    placeholders = ", ".join("?" for _ in names)
    cur = conn.execute(
        f"UPDATE data_entity SET connection_name=?, updated_at=datetime('now') "
        f"WHERE name IN ({placeholders})",
        [connection_name, *names],
    )
    conn.commit()
    return cur.rowcount


def record_connection_test(name: str, ok: bool) -> None:
    conn = get_conn()
    conn.execute(
        "UPDATE data_connection SET last_test_at=datetime('now'), last_test_ok=? "
        "WHERE name=?",
        (1 if ok else 0, name),
    )
    conn.commit()


# ---- 默认连接 ----


def get_default_connection_name() -> str | None:
    """取默认连接名。未设置或指向的连接已不存在时返回 None。"""
    name = get_meta("default_connection")
    if not name:
        return None
    if get_connection(name) is None:
        return None
    return name


def set_default_connection_name(name: str) -> None:
    set_meta("default_connection", name)


def resolve_default_connection_name() -> str | None:
    """确定当前默认连接：优先取 meta，其次是名为 default 的连接，最后取第一个启用的连接。"""
    name = get_default_connection_name()
    if name:
        return name
    if get_connection("default") is not None:
        return "default"
    for row in list_connections():
        if row.get("enabled"):
            return row["name"]
    return None


# ---- data_entity ----

# ---- 项目（project）----
# 项目名保存在两个地方：
#   1. data_entity.project —— 接口所属项目（真正的归属来源）
#   2. data_layer_project  —— 尚无接口的空项目（否则建了空项目 tab 会消失）


def list_projects() -> list[dict]:
    """列出所有项目及各自的接口数量（含空项目）。"""
    rows = get_conn().execute(
        "SELECT project AS name, COUNT(*) AS n FROM data_entity GROUP BY project"
    ).fetchall()
    counts = {row["name"]: row["n"] for row in rows}
    for name in list_empty_projects():
        counts.setdefault(name, 0)
    return [{"name": k, "count": v} for k, v in sorted(counts.items())]


def entities_in_project(project: str) -> list[dict]:
    rows = get_conn().execute(
        "SELECT * FROM data_entity WHERE project=? ORDER BY name", (project,)
    ).fetchall()
    return [dict(row) for row in rows]


def move_entities_to_project(
    target_project: str, renames: list[tuple[str, str]]
) -> int:
    """把若干接口迁移到 target_project，并在**一个事务**里同步改接口名。

    renames: [(旧名, 新名)]，新名已按目标项目前缀算好。
    与 rename_project_entities 同理，改名走「旧名→临时名→新名」两步，
    避免新名与尚存的旧名撞唯一约束；任一步失败整体回滚。

    返回改动行数（= len(renames)）。
    """
    if not renames:
        return 0
    conn = get_conn()
    tmp_prefix = "__tmp__move__"
    try:
        conn.execute("BEGIN")
        for old_name, _ in renames:
            conn.execute(
                "UPDATE data_entity SET name=?, updated_at=datetime('now') WHERE name=?",
                (tmp_prefix + old_name, old_name),
            )
        for old_name, new_name in renames:
            conn.execute(
                "UPDATE data_entity SET name=?, project=?, updated_at=datetime('now') "
                "WHERE name=?",
                (new_name, target_project, tmp_prefix + old_name),
            )
        conn.execute("COMMIT")
        return len(renames)
    except Exception:
        conn.execute("ROLLBACK")
        raise


def rename_project(old: str, new: str) -> int:
    """项目改名：把该项目的所有接口改挂到新项目名下。"""
    conn = get_conn()
    cur = conn.execute(
        "UPDATE data_entity SET project=?, updated_at=datetime('now') WHERE project=?",
        (new, old),
    )
    conn.commit()
    return cur.rowcount


def rename_entity(old_name: str, new_name: str) -> None:
    conn = get_conn()
    conn.execute(
        "UPDATE data_entity SET name=?, updated_at=datetime('now') WHERE name=?",
        (new_name, old_name),
    )
    conn.commit()


def rename_project_entities(
    old_project: str, new_project: str, renames: list[tuple[str, str]]
) -> int:
    """项目改名：在**一个事务**里同时改接口名和所属项目，返回改动的接口数。

    两者必须原子完成——之前只改了 name，没改 project，导致新项目标签下
    查不到原来的接口（接口明细「消失」）。

    改名分两步走，避免新名与尚存的旧名撞唯一约束：
        1. 所有旧名 → 带临时后缀的占位名；
        2. 占位名 → 最终新名。
    任何一步失败都整体回滚，不会留下「改了一半」的库。
    """
    conn = get_conn()
    tmp_prefix = "__tmp__rename__"
    try:
        conn.execute("BEGIN")
        for old_name, _ in renames:
            conn.execute(
                "UPDATE data_entity SET name=?, updated_at=datetime('now') WHERE name=?",
                (tmp_prefix + old_name, old_name),
            )
        for old_name, new_name in renames:
            conn.execute(
                "UPDATE data_entity SET name=?, updated_at=datetime('now') WHERE name=?",
                (new_name, tmp_prefix + old_name),
            )
        # 所属项目一并改到新名下（这是「接口留在新标签里」的关键）
        cur = conn.execute(
            "UPDATE data_entity SET project=?, updated_at=datetime('now') WHERE project=?",
            (new_project, old_project),
        )
        changed = cur.rowcount
        # module 是项目内的业务区块，AI 配置时强制填成项目名。
        # 等于旧项目名的 module 跟着改名，避免「module 还是旧项目名」的数据不一致。
        conn.execute(
            "UPDATE data_entity SET module=?, updated_at=datetime('now') "
            "WHERE project=? AND module=?",
            (new_project, new_project, old_project),
        )
        conn.execute("COMMIT")
        return changed
    except Exception:
        conn.execute("ROLLBACK")
        raise


def project_exists(project: str) -> bool:
    row = get_conn().execute(
        "SELECT 1 FROM data_entity WHERE project=? LIMIT 1", (project,)
    ).fetchone()
    if row:
        return True
    row = get_conn().execute(
        "SELECT 1 FROM data_layer_project WHERE name=? LIMIT 1", (project,)
    ).fetchone()
    return row is not None


# ---- 空项目（尚未添加任何接口的项目也要能显示为 tab）----


# ---- 表收藏与说明（table_note）----


def list_table_notes(connection_name: str, object_kind: str | None = None) -> list[dict]:
    """取某连接下所有「已收藏或已写说明」的对象。

    @param object_kind  只取某类：'table'（表/视图）或 'routine'（函数/存储过程）；
                        不传则全取（每条记录都带 object_kind 字段）。
    """
    sql = (
        "SELECT table_name, pinned, note, updated_at, "
        "COALESCE(object_kind, 'table') AS object_kind FROM table_note "
        "WHERE connection_name=? AND (pinned=1 OR (note IS NOT NULL AND note<>''))"
    )
    params: list = [connection_name]
    if object_kind:
        sql += " AND COALESCE(object_kind, 'table')=?"
        params.append(object_kind)
    sql += " ORDER BY pinned DESC, table_name"
    rows = get_conn().execute(sql, params).fetchall()
    return [dict(row) for row in rows]


def upsert_table_note(
    connection_name: str,
    table_name: str,
    pinned: bool,
    note: str,
    object_kind: str = "table",
) -> None:
    """保存一个对象的收藏状态与说明。

    两者都为空（未收藏且无说明）时删除记录，避免表里堆积无意义的行。

    @param object_kind  'table'（表/视图，参与定表）或 'routine'（函数/存储过程，只给 AI 参考）
    """
    conn = get_conn()
    note = (note or "").strip()
    kind = "routine" if object_kind == "routine" else "table"
    if not pinned and not note:
        conn.execute(
            "DELETE FROM table_note WHERE connection_name=? AND table_name=?",
            (connection_name, table_name),
        )
        conn.commit()
        return
    conn.execute(
        "INSERT INTO table_note(connection_name, table_name, pinned, note, updated_at, object_kind) "
        "VALUES(?,?,?,?,datetime('now'),?) "
        "ON CONFLICT(connection_name, table_name) DO UPDATE SET "
        "pinned=excluded.pinned, note=excluded.note, updated_at=excluded.updated_at, "
        "object_kind=excluded.object_kind",
        (connection_name, table_name, 1 if pinned else 0, note, kind),
    )
    conn.commit()


def list_empty_projects() -> list[str]:
    rows = get_conn().execute(
        "SELECT name FROM data_layer_project ORDER BY name"
    ).fetchall()
    return [row["name"] for row in rows]


def add_empty_project(name: str) -> None:
    conn = get_conn()
    conn.execute(
        "INSERT INTO data_layer_project(name) VALUES(?) ON CONFLICT(name) DO NOTHING",
        (name,),
    )
    conn.commit()


def remove_empty_project(name: str) -> None:
    conn = get_conn()
    conn.execute("DELETE FROM data_layer_project WHERE name=?", (name,))
    conn.commit()


def rename_empty_project(old: str, new: str) -> None:
    """把空项目登记表里的 old 改成 new。

    注意：不能用「先 DELETE new 再 UPDATE」的写法——new 若恰好是一个
    已登记的空项目，会被误删。这里直接把旧行改名，冲突时忽略。
    """
    conn = get_conn()
    conn.execute(
        "UPDATE OR IGNORE data_layer_project SET name=? WHERE name=?", (new, old)
    )
    conn.execute("DELETE FROM data_layer_project WHERE name=?", (old,))
    conn.commit()


def count_project_entities(project: str) -> int:
    row = get_conn().execute(
        "SELECT COUNT(*) AS n FROM data_entity WHERE project=?", (project,)
    ).fetchone()
    return int(row["n"])


def list_entities() -> list[dict]:
    rows = get_conn().execute(
        "SELECT * FROM data_entity ORDER BY module, name"
    ).fetchall()
    return [dict(row) for row in rows]


def get_entity_row(name: str) -> dict | None:
    row = get_conn().execute(
        "SELECT * FROM data_entity WHERE name=?", (name,)
    ).fetchone()
    return dict(row) if row else None


def get_entity_row_by_id(entity_id: int) -> dict | None:
    row = get_conn().execute(
        "SELECT * FROM data_entity WHERE id=?", (entity_id,)
    ).fetchone()
    return dict(row) if row else None


def upsert_entity(payload: dict, entity_id: int | None = None) -> int:
    """保存实体配置，返回其 id。

    **按 id 判定新增还是更新**：id 是稳定身份，名称会变。
    早期实现按 name 判定，导致「改名 = 新增一条」，已修正。
    """
    conn = get_conn()
    target_id = entity_id
    if target_id is None and payload.get("id") is not None:
        target_id = int(payload["id"])

    if target_id is not None:
        exists = conn.execute(
            "SELECT id, name FROM data_entity WHERE id=?", (target_id,)
        ).fetchone()
        if exists is None:
            raise ValueError(f"要更新的配置 id={target_id} 不存在")

        # 名称允许修改，但必须保持全库唯一（排除自身）
        new_name = payload.get("name")
        if new_name is not None and new_name != exists["name"]:
            dup = conn.execute(
                "SELECT id FROM data_entity WHERE name=? AND id<>?",
                (new_name, target_id),
            ).fetchone()
            if dup is not None:
                raise ValueError(f"名称「{new_name}」已被 id={dup['id']} 使用")

        # 除 id 外的所有字段都参与更新，包括 name
        cols = [k for k in payload if k != "id"]
        assignments = ", ".join(f"{c}=?" for c in cols)
        conn.execute(
            f"UPDATE data_entity SET {assignments}, updated_at=datetime('now') "
            f"WHERE id=?",
            [payload[c] for c in cols] + [target_id],
        )
        conn.commit()
        return target_id

    # 新增：名称必须唯一
    dup = conn.execute(
        "SELECT id FROM data_entity WHERE name=?", (payload["name"],)
    ).fetchone()
    if dup is not None:
        raise ValueError(f"名称「{payload['name']}」已被 id={dup['id']} 使用")

    cols = [k for k in payload if k != "id"]
    placeholders = ", ".join("?" for _ in cols)
    cur = conn.execute(
        f"INSERT INTO data_entity({', '.join(cols)}) VALUES({placeholders})",
        [payload[c] for c in cols],
    )
    conn.commit()
    return int(cur.lastrowid)


def delete_entity(entity_id: int) -> int:
    """按 id 删除实体配置，返回删除行数。业务库中的数据不受影响。"""
    conn = get_conn()
    cur = conn.execute("DELETE FROM data_entity WHERE id=?", (entity_id,))
    conn.commit()
    return cur.rowcount


def set_entity_enabled(entity_id: int, enabled: bool) -> int:
    conn = get_conn()
    cur = conn.execute(
        "UPDATE data_entity SET enabled=?, updated_at=datetime('now') WHERE id=?",
        (1 if enabled else 0, entity_id),
    )
    conn.commit()
    return cur.rowcount
