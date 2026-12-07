"""全局配置：路径、端口、密钥、超时、批量上限。

设计原则：
- 连接串与密码不进代码，存在 SQLite `data_connection` 表，密码用 Fernet 加密；
- 加密密钥从环境变量（或程序目录下的 .env）读，不进库、不进日志；
- 其余参数可用环境变量覆盖，便于不同部署形态复用同一份代码；
- **路径类配置允许写相对路径**，相对值一律按程序所在目录解析：.env 里写
  ``data/sqliteFolder``，整个程序目录拷到别的机器或换盘符部署都不用改配置。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

# 本文件在 app/config/settings.py，项目根目录需要上溯三层
BASE_DIR = Path(__file__).resolve().parent.parent.parent

APP_NAME = "datacentor"
APP_TITLE = "DataCentor 数据中心 API"
APP_VERSION = "3.0.0"


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def _env_int(name: str, default: int) -> int:
    raw = _env(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_path(name: str, default: Path) -> Path:
    """路径类配置：未设置用默认值；绝对路径原样用；相对路径按程序目录解析。

    相对路径是可迁移部署的关键 —— .env 里写 ``data/sqliteFolder``，
    程序放到 ``E:\\DataCentor`` 还是 ``D:\\apps\\DataCentor`` 都直接可用，
    拷目录即搬家，不需要再改任何配置。
    """
    raw = _env(name)
    if not raw:
        return default
    path = Path(raw)
    return path if path.is_absolute() else (BASE_DIR / path)


@dataclass(frozen=True)
class Settings:
    """运行期设置。每次读取环境变量会影响测试隔离，故统一从这里取。"""

    host: str
    port: int
    db_path: Path
    log_dir: Path
    # 文件数据库（SQLite）的存放根目录：用户上传的 .db 一律落在它下面
    sqlite_folder: Path
    secret_key: str
    secret_key_env: str
    connect_timeout: int
    command_timeout: int
    lock_timeout_ms: int
    batch_limit: int
    page_size_default: int
    page_size_max: int
    base_path: str
    # 上传文件大小上限（字节），默认 512 MB
    upload_max_bytes: int

    @property
    def masked_secret_present(self) -> bool:
        return bool(self.secret_key)

    def public_info(self) -> dict:
        """可安全暴露给页面的信息（绝不含密钥）。"""
        return {
            "app": APP_NAME,
            "version": APP_VERSION,
            "port": self.port,
            "db_path": str(self.db_path),
            "sqlite_folder": str(self.sqlite_folder),
            "secret_key_present": self.masked_secret_present,
            "secret_key_env": self.secret_key_env,
            "batch_limit": self.batch_limit,
            "base_path": self.base_path,
        }


def load_settings() -> Settings:
    # 三个数据目录默认都落在 <程序目录>/data 下，随程序目录一起搬家
    db_path = _env_path("DC_DB_PATH", BASE_DIR / "data" / "data_entity.db")
    base_path = _env("DC_BASE_PATH").rstrip("/")
    if base_path and not base_path.startswith("/"):
        base_path = "/" + base_path
    # 文件数据库存放目录。环境变量名用 DC_SQLITE_FOLDER；
    # 历史/手写环境变量里出现过少了 L 的拼写（DC_SQLITE_FOLER），一并认。
    sqlite_folder = _env_path(
        "DC_SQLITE_FOLDER",
        _env_path("DC_SQLITE_FOLER", BASE_DIR / "data" / "sqliteFolder"),
    )
    return Settings(
        host=_env("DC_HOST", "0.0.0.0"),
        port=_env_int("DC_PORT", 8009),
        db_path=db_path,
        log_dir=_env_path("DC_LOG_DIR", BASE_DIR / "data" / "logs"),
        sqlite_folder=sqlite_folder,
        secret_key=_env("DC_SECRET_KEY"),
        secret_key_env="DC_SECRET_KEY",
        connect_timeout=_env_int("DC_CONNECT_TIMEOUT", 5),
        command_timeout=_env_int("DC_COMMAND_TIMEOUT", 30),
        lock_timeout_ms=_env_int("DC_LOCK_TIMEOUT_MS", 10000),
        batch_limit=_env_int("DC_BATCH_LIMIT", 1000),
        page_size_default=20,
        page_size_max=500,
        base_path=base_path,
        upload_max_bytes=_env_int("DC_UPLOAD_MAX_MB", 512) * 1024 * 1024,
    )


SETTINGS = load_settings()
