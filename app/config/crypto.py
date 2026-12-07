"""密码对称加密（设计方案 8.5）。

密钥从环境变量读（默认 DC_SECRET_KEY），不进库、不进代码、不进日志。
密钥缺失时不报错，返回 None，由上层给出明确提示。
"""

from __future__ import annotations

import base64
import hashlib

from ..config.settings import SETTINGS


def _fernet(secret: str):
    from cryptography.fernet import Fernet

    # 任意长度口令 → 32 字节 → urlsafe base64，满足 Fernet 要求
    digest = hashlib.sha256(secret.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_password(plain: str) -> str:
    """加密。未配置密钥时抛出明确异常，绝不落明文。"""
    if not SETTINGS.secret_key:
        raise RuntimeError(
            f"环境变量 {SETTINGS.secret_key_env} 未设置，无法加密连接密码"
        )
    return _fernet(SETTINGS.secret_key).encrypt(plain.encode("utf-8")).decode("ascii")


def decrypt_password(cipher: str) -> str:
    if not cipher:
        return ""
    if not SETTINGS.secret_key:
        raise RuntimeError(
            f"环境变量 {SETTINGS.secret_key_env} 未设置，无法解密连接密码"
        )
    return _fernet(SETTINGS.secret_key).decrypt(cipher.encode("ascii")).decode("utf-8")
