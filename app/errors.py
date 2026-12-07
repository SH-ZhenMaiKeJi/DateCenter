"""可预期的业务错误，统一转换为 {"success": false, "code", "message"} 响应。

错误码表见设计方案 11.4。
"""

from __future__ import annotations

from typing import Any


class AppError(Exception):
    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}

    def to_payload(self) -> dict:
        body: dict[str, Any] = {
            "success": False,
            "code": self.code,
            "message": self.message,
        }
        if self.details:
            body["details"] = self.details
        return body


# ---- 常用构造器：集中一处，避免各处写错状态码 ----


def entity_not_found(name: str) -> AppError:
    return AppError(404, "ENTITY_NOT_FOUND", f"实体「{name}」不存在")


def entity_disabled(name: str) -> AppError:
    return AppError(400, "ENTITY_DISABLED", f"实体「{name}」已停用")


def action_not_allowed(name: str, action: str) -> AppError:
    return AppError(400, "ACTION_NOT_ALLOWED", f"实体「{name}」不允许「{action}」")


def field_not_readable(name: str, field: str) -> AppError:
    return AppError(
        400, "FIELD_NOT_READABLE", f"列「{field}」不在实体「{name}」的可读范围内"
    )


def field_not_writable(name: str, field: str) -> AppError:
    return AppError(
        400, "FIELD_NOT_WRITABLE", f"字段「{field}」不在实体「{name}」的可写范围内"
    )


def required_field_missing(name: str, columns: list[str], source: str = "配置") -> AppError:
    return AppError(
        400,
        "REQUIRED_FIELD_MISSING",
        f"实体「{name}」缺少不可为空字段：{', '.join(columns)}",
        {"missing": columns, "source": source},
    )


def required_field_empty(name: str, columns: list[str]) -> AppError:
    return AppError(
        400,
        "REQUIRED_FIELD_EMPTY",
        f"实体「{name}」不可为空字段被置为空：{', '.join(columns)}",
        {"empty": columns},
    )


def bad_condition(message: str) -> AppError:
    return AppError(400, "BAD_CONDITION", message)


def no_identity_key(name: str) -> AppError:
    return AppError(400, "NO_IDENTITY_KEY", f"实体「{name}」没有联合主键，不能执行「更新」")
