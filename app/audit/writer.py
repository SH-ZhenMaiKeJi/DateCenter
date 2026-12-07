"""审计写入（设计方案 5.4）。

异步批量写：请求只投递队列，后台线程每 N 条或每 M 秒落库。
审计失败只记日志，绝不回滚业务。
"""

from __future__ import annotations

import json
import logging
import queue
import threading
from datetime import datetime
from typing import Any

from ..db import sqlite as sqlite_db

log = logging.getLogger("datacentor.audit")

_QUEUE: "queue.Queue[dict]" = queue.Queue(maxsize=10000)
_worker: threading.Thread | None = None
_stop = threading.Event()
_lock = threading.Lock()

BATCH_SIZE = 50
FLUSH_SECONDS = 2.0


def record(
    entity: str,
    action: str,
    *,
    primitive: str | None = None,
    key_value: Any = None,
    changes: Any = None,
    source: str | None = None,
    success: bool = True,
    error: str | None = None,
) -> None:
    item = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "entity": entity,
        "action": action,
        "primitive": primitive,
        "key_value": _dumps(key_value),
        "changes": _dumps(changes),
        "source": source,
        "success": 1 if success else 0,
        "error": error,
    }
    try:
        _QUEUE.put_nowait(item)
    except queue.Full:
        log.warning("审计队列已满，丢弃一条审计记录")


def _dumps(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(value)


def _flush_batch(items: list[dict]) -> None:
    if not items:
        return
    conn = sqlite_db.get_conn()
    conn.executemany(
        "INSERT INTO data_audit"
        "(ts, entity, action, primitive, key_value, changes, source, success, error) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        [
            (
                i["ts"], i["entity"], i["action"], i["primitive"], i["key_value"],
                i["changes"], i["source"], i["success"], i["error"],
            )
            for i in items
        ],
    )
    conn.commit()


def _run() -> None:
    buffer: list[dict] = []
    while not _stop.is_set():
        try:
            item = _QUEUE.get(timeout=FLUSH_SECONDS)
            buffer.append(item)
            while len(buffer) < BATCH_SIZE:
                try:
                    buffer.append(_QUEUE.get_nowait())
                except queue.Empty:
                    break
            if len(buffer) >= BATCH_SIZE:
                _safe_flush(buffer)
                buffer = []
        except queue.Empty:
            if buffer:
                _safe_flush(buffer)
                buffer = []


def _safe_flush(items: list[dict]) -> None:
    try:
        _flush_batch(items)
    except Exception as exc:  # noqa: BLE001 - 审计旁路，失败不影响业务
        log.warning("审计写入失败（已丢弃 %d 条）：%s", len(items), exc)


def start() -> None:
    global _worker
    with _lock:
        if _worker is not None and _worker.is_alive():
            return
        _stop.clear()
        _worker = threading.Thread(target=_run, name="audit-writer", daemon=True)
        _worker.start()


def stop(timeout: float = 3.0) -> None:
    _stop.set()
    worker = _worker
    if worker is not None:
        worker.join(timeout=timeout)
    # 尽力把剩余队列写完，不保证成功
    rest: list[dict] = []
    while True:
        try:
            rest.append(_QUEUE.get_nowait())
        except queue.Empty:
            break
        if len(rest) >= BATCH_SIZE:
            _safe_flush(rest)
            rest = []
    _safe_flush(rest)


def pending() -> int:
    return _QUEUE.qsize()
