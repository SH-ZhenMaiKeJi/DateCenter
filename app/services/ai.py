"""AI 调用封装：本地千问为主，DeepSeek 云端为兜底。

本地（llama.cpp 风格）：
- 地址 http://127.0.0.1:8080/v1/chat/completions（由 DC_AI_URL 覆盖）
- 参数用 num_predict / think:false，响应 choices[0].message.content

云端（OpenAI 风格）：
- 地址 https://api.deepseek.com/chat/completions，模型 deepseek-flash
- 参数用 max_tokens / thinking:{type:disabled} + reasoning_effort:none
- **两家的输出长度参数名不同，写错不报错、只是静默失效**，这是最容易踩的坑

密钥一律只从环境变量读取，不写进代码、不入库。
"""

from __future__ import annotations

import logging
import os
from typing import Any

import httpx

log = logging.getLogger("datacentor.ai")

DEFAULT_URL = "http://127.0.0.1:8080/v1/chat/completions"
DEFAULT_MODEL = "local-model"

# 云端兜底（DeepSeek Flash）
CLOUD_URL = "https://api.deepseek.com/chat/completions"
CLOUD_MODEL = "deepseek-flash"


class AIError(Exception):
    def __init__(self, message: str, detail: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.detail = detail


def ai_config() -> dict[str, str]:
    return {
        "url": (os.getenv("DC_AI_URL") or DEFAULT_URL).strip(),
        "model": (os.getenv("DC_AI_MODEL") or DEFAULT_MODEL).strip(),
        "api_key": (os.getenv("DC_AI_KEY") or "").strip(),
    }


def cloud_config() -> dict[str, str]:
    """云端兜底配置。密钥只从环境变量读，未配置时该功能自动不可用。"""
    return {
        "url": (os.getenv("DC_CLOUD_AI_URL") or CLOUD_URL).strip(),
        "model": (os.getenv("DC_CLOUD_AI_MODEL") or CLOUD_MODEL).strip(),
        "api_key": (os.getenv("DC_CLOUD_AI_KEY") or "").strip(),
    }


def is_enabled() -> bool:
    """设置 DC_AI_DISABLED=1 可整体关闭 AI 功能。"""
    return (os.getenv("DC_AI_DISABLED") or "").lower() not in ("1", "true", "yes", "on")


def cloud_enabled() -> bool:
    """云端可用的条件：AI 没被整体关闭、且配了密钥。"""
    if not is_enabled():
        return False
    if (os.getenv("DC_CLOUD_AI_DISABLED") or "").lower() in ("1", "true", "yes", "on"):
        return False
    return bool(cloud_config()["api_key"])


def _post_chat(
    url: str,
    body: dict[str, Any],
    headers: dict[str, str],
    timeout: float,
    label: str,
) -> str:
    """发一次请求并取正文，统一处理超时/HTTP 错误/结构异常。"""
    try:
        resp = httpx.post(url, json=body, headers=headers, timeout=timeout)
    except httpx.TimeoutException as exc:
        raise AIError(f"{label}响应超时", str(exc)) from exc
    except httpx.HTTPError as exc:
        raise AIError(f"无法连接{label}", str(exc)) from exc

    if resp.status_code != 200:
        raise AIError(f"{label}返回 HTTP {resp.status_code}", resp.text[:500])

    try:
        data = resp.json()
        content = data["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise AIError(f"{label}响应格式无法解析", resp.text[:500]) from exc

    if not content or not str(content).strip():
        raise AIError(f"{label}返回了空内容", "")

    return str(content).strip()


def chat_local(
    system_prompt: str,
    user_prompt: str,
    *,
    temperature: float = 0.0,
    max_tokens: int = 4096,
    timeout: float = 120.0,
) -> str:
    """调用本地千问。"""
    cfg = ai_config()
    headers = {"Content-Type": "application/json"}
    if cfg["api_key"]:
        headers["Authorization"] = f"Bearer {cfg['api_key']}"

    body: dict[str, Any] = {
        "model": cfg["model"],
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "stream": False,
        "num_predict": max_tokens,      # ← 本地风格
        "temperature": temperature,
        "top_p": 1.0,
        "think": False,                 # 关闭思考
    }
    content = _post_chat(cfg["url"], body, headers, timeout, "本地千问")
    log.info("本地千问完成，输入 %s 字符，输出 %s 字符", len(user_prompt), len(content))
    return content


def chat_cloud(
    system_prompt: str,
    user_prompt: str,
    *,
    temperature: float = 0.0,
    max_tokens: int = 4096,
    timeout: float = 120.0,
) -> str:
    """调用 DeepSeek 云端（关闭深度思考）。"""
    if not cloud_enabled():
        raise AIError("云端模型未配置密钥（环境变量 DC_CLOUD_AI_KEY）")

    cfg = cloud_config()
    headers = {
        "Authorization": f"Bearer {cfg['api_key']}",
        "Content-Type": "application/json",
    }
    body: dict[str, Any] = {
        "model": cfg["model"],
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "stream": False,
        "max_tokens": max_tokens,       # ← 云端风格，与本地不同
        "temperature": temperature,
        "top_p": 0.1,
        "thinking": {"type": "disabled"},   # 关闭思考
        "reasoning_effort": "none",
    }
    content = _post_chat(cfg["url"], body, headers, timeout, "DeepSeek")
    log.info("DeepSeek 完成，输入 %s 字符，输出 %s 字符", len(user_prompt), len(content))
    return content


def chat(
    system_prompt: str,
    user_prompt: str,
    *,
    temperature: float = 0.0,
    max_tokens: int = 4096,
    timeout: float = 120.0,
) -> str:
    """默认调用本地千问。失败不自动切云端——兜底由调用方按业务条件决定。"""
    if not is_enabled():
        raise AIError("AI 功能已关闭（环境变量 DC_AI_DISABLED）")
    return chat_local(
        system_prompt, user_prompt,
        temperature=temperature, max_tokens=max_tokens, timeout=timeout,
    )


def extract_json(text: str) -> dict:
    """从模型输出中提取 JSON 对象。

    模型常在 JSON 外包裹 ```json 代码块或说明文字，这里做容错解析。
    """
    import json
    import re

    raw = text.strip()

    # 1) 去掉 ```json ... ``` 包裹
    fence = re.search(r"```(?:json)?\s*(.+?)\s*```", raw, re.S)
    if fence:
        raw = fence.group(1).strip()

    # 2) 直接解析
    try:
        value = json.loads(raw)
        if isinstance(value, dict):
            return value
    except ValueError:
        pass

    # 3) 截取第一个 { 到最后一个 }
    start = raw.find("{")
    end = raw.rfind("}")
    if start != -1 and end > start:
        try:
            value = json.loads(raw[start : end + 1])
            if isinstance(value, dict):
                return value
        except ValueError as exc:
            raise AIError("AI 返回的内容不是合法 JSON", raw[:800]) from exc

    raise AIError("AI 返回的内容中找不到 JSON", raw[:800])


# ---------------------------------------------------------------------------
# 多模态转发（发票 OCR）
# ---------------------------------------------------------------------------
#
# 为什么需要它：浏览器不能直连模型服务（安全策略 / 跨域 / file:// 拦截），
# 统一由数据中心 8009 转发。``chat()`` / ``chat_local()`` 只会发
# ``{role, content: "纯文本"}``，发不了图片；而 glm-ocr-pages 这类 OCR 模型
# 要求 content 是**数组**且必须含 image_url 项，否则服务端直接 400
# 「没有找到 image_url / file 内容」。所以单开一个函数，形状与上面几个区分开。
#
# 刻意不做的事：只转发「文本 + 一张图」，不暴露任意 model 名。
# 模型名由环境变量 DC_OCR_MODEL 固定，避免前端被当成任意模型的口子。

DEFAULT_OCR_MODEL = "glm-ocr-pages"
# 服务端 max_tokens 有硬顶，超过会被静默钳制（不报错，只是输出被截断）
OEM_DEFAULT_TOKENS = 4096
# 一页 A4 扫描件 300dpi 约 2~4MB，base64 后再放大 1.33 倍，留足余量
OCR_TIMEOUT = 180.0


def ocr_config() -> dict[str, str]:
    """OCR 走与本地千问同一台机器，但模型名单独配。"""
    cfg = ai_config()
    return {
        # 复用 DC_AI_URL 的主机部分，只把 model 换成 OCR 模型
        "url": (os.getenv("DC_OCR_URL") or cfg["url"]).strip(),
        "model": (os.getenv("DC_OCR_MODEL") or DEFAULT_OCR_MODEL).strip(),
        "api_key": cfg["api_key"],
    }


def _check_image_url(item: str) -> str:
    """校验一张图是 base64 内联数据，拒绝外链（避免被当图床/SSRF 跳板）。"""
    url_value = (item or "").strip()
    if not url_value.startswith("data:"):
        raise AIError("image 必须是 data: 开头的 base64 内联数据")
    if ";base64," not in url_value:
        raise AIError("image 必须是 base64 编码的 data URL")
    return url_value


def chat_image(
    prompt: str,
    images: str | list[str],
    *,
    timeout: float = OCR_TIMEOUT,
) -> str:
    """把「提示词 + N 张图」发给多模态模型，返回纯文本。

    ``images`` 接受单个 data URL 或它们的列表。glm-ocr-pages 收到多张图时
    **在模型内部并发按页处理**，返回的每页之间用 ``--- page k/n ---`` 分隔
    ——所以调用方一次把全部图发过来即可，不要在外面自己开并发。

    每个元素必须是 ``data:image/xxx;base64,...`` 或 ``data:application/pdf;...``。
    其他形态（http:// 外链等）一律拒绝。
    """
    if not is_enabled():
        raise AIError("AI 功能已关闭（环境变量 DC_AI_DISABLED）")
    if not (prompt or "").strip():
        raise AIError("缺少 prompt（识别要求）")

    if isinstance(images, str):
        images = [images]
    urls = [_check_image_url(x) for x in (images or [])]
    if not urls:
        raise AIError("至少需要一张图")

    cfg = ocr_config()
    headers = {"Content-Type": "application/json"}
    if cfg["api_key"]:
        headers["Authorization"] = f"Bearer {cfg['api_key']}"

    content_items: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    content_items.extend(
        {"type": "image_url", "image_url": {"url": u}} for u in urls
    )

    body: dict[str, Any] = {
        "model": cfg["model"],
        "messages": [{"role": "user", "content": content_items}],
        "stream": False,
        "temperature": 0.0,
        # 服务端 max_tokens 硬顶 8192，超出会被静默钳制（#127 第 4.1/6 节），
        # 所以这里宁可写死默认值，也不要跟着页数无限抬高蒙人。
        # 单页正文通常 300~900 token，4096 足够；截断时服务端会自动按
        # trunc_retry_tokens=8192 重跑一次，并在 content 里留下截断注释。
        "max_tokens": OEM_DEFAULT_TOKENS,
    }
    content = _post_chat(cfg["url"], body, headers, timeout, "OCR 模型")
    log.info(
        "OCR 完成：模型 %s，%s 张图，输出 %s 字符",
        cfg["model"], len(urls), len(content),
    )
    return content

