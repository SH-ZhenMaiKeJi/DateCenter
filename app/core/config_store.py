"""配置仓库：SQLite 读取 + 内存缓存 + 重载（设计方案 5.3）。

缓存只读，不做写入缓冲。任何保存动作后主动调用 reload()。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ..db import dialect
from ..db import sqlite as sqlite_db
from .entity import Entity


@dataclass
class ConfigSnapshot:
    entities: dict[str, Entity] = field(default_factory=dict)
    connections: dict[str, dict] = field(default_factory=dict)
    loaded_at: str = ""
    # 启动/重载时探测到的告警（如唯一索引缺失），供 /admin 横幅使用
    warnings: list[dict] = field(default_factory=list)


class ConfigStore:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._snapshot = ConfigSnapshot()

    # ---------------- 读 ----------------

    @property
    def snapshot(self) -> ConfigSnapshot:
        return self._snapshot

    def get_entity(self, name: str) -> Entity | None:
        return self._snapshot.entities.get(name)

    def get_connection(self, name: str = "default") -> dict | None:
        return self._snapshot.connections.get(name)

    def entities(self) -> list[Entity]:
        return sorted(
            self._snapshot.entities.values(),
            key=lambda e: (e.project or "", e.module or "", e.name),
        )

    def connections(self) -> list[dict]:
        return list(self._snapshot.connections.values())

    def warnings(self) -> list[dict]:
        return list(self._snapshot.warnings)

    # ---------------- 写 ----------------

    def reload(self, connection_probe: Any = None) -> ConfigSnapshot:
        """全量重载。

        connection_probe: 可选回调 (entity) -> list[Issue]，
        用于在重载时核对唯一索引（设计方案 6.8）。
        """
        with self._lock:
            connections = {
                row["name"]: row for row in sqlite_db.list_connections()
            }
            # 默认连接（未显式指定 connection_name 的实体回落到它）
            default_connection = sqlite_db.resolve_default_connection_name() or ""

            entities: dict[str, Entity] = {}
            for row in sqlite_db.list_entities():
                try:
                    entity = Entity.from_row(row)
                except (KeyError, TypeError, ValueError):
                    # 单条配置坏了不应拖垮整个服务；跳过并告警
                    continue
                # 实体本身不存 db_type：由它引用的连接决定 SQL 方言。
                config = connections.get(entity.connection_name)
                if config is None and default_connection:
                    config = connections.get(default_connection)
                entity.db_type = dialect.db_type_of(config)
                entities[entity.name] = entity

            # 探测回调（如唯一索引核对）会通过 STORE 读取连接配置，
            # 因此必须先把本轮的新快照挂上，否则回调读到的是上一轮的旧快照，
            # 会误报「实体引用的连接不存在」。
            self._snapshot = ConfigSnapshot(
                entities=entities,
                connections=connections,
                loaded_at=datetime.now().isoformat(timespec="seconds"),
                warnings=[],
            )

            warnings: list[dict] = []
            if connection_probe is not None:
                for entity in entities.values():
                    if not entity.enabled:
                        continue
                    try:
                        for issue in connection_probe(entity):
                            item = issue.to_dict()
                            item["entity"] = entity.name
                            warnings.append(item)
                    except Exception as exc:  # noqa: BLE001 - 探测失败不影响重载
                        warnings.append(
                            {
                                "code": "PROBE_FAILED",
                                "level": "warning",
                                "entity": entity.name,
                                "message": f"无法核对实体「{entity.name}」的表结构：{exc}",
                            }
                        )

            # 探测完成后把告警写回快照
            snapshot = self._snapshot
            snapshot.warnings = warnings
            self._snapshot = snapshot
            sqlite_db.set_meta("last_reload", snapshot.loaded_at)
            return snapshot

    def clear(self) -> None:
        with self._lock:
            self._snapshot = ConfigSnapshot()


STORE = ConfigStore()
