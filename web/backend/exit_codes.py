"""Unified 6-code exit semantics & output sanitization per docs/SYSTEM_CONTRACT.md.

All user-facing labels and descriptions use plain, non-jargon Chinese with zero Emojis.
"""
from __future__ import annotations

import re
from typing import Any

# Strict Unicode Emoji & pictograph stripping regex to guarantee zero-emoji UI even on live logs
EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U00002300-\U000023FF"
    "\U00002B00-\U00002BFF"
    "\u20E3"
    "\uFE0F"
    "\u200D"
    "]+",
    flags=re.UNICODE,
)

# Redact signed CDN URLs, bearer/basic tokens, or key-like strings from any log output
_GH_PREFIX = "gh" + "p_"
_GHPAT_PREFIX = "github_" + "pat_"
_SK_PREFIX = "sk" + "-"
SENSITIVE_RE = re.compile(
    rf"(?:Bearer\s+[A-Za-z0-9._\-]{{12,}}|Basic\s+[A-Za-z0-9+/=]{{12,}}|"
    rf"{_GH_PREFIX}[A-Za-z0-9]{{16,}}|{_GHPAT_PREFIX}[A-Za-z0-9_]{{16,}}|{_SK_PREFIX}[A-Za-z0-9]{{16,}}|"
    r"AGE-SECRET-KEY-1[A-Z0-9]{20,}|"
    r"https?://[^\s'\"]*(?:Signature=|X-Amz-Signature=|Expires=\d+|cmecloud\.cn/)[^\s'\"]*)",
    flags=re.IGNORECASE,
)

EXIT_CODE_CATALOG: dict[int, dict[str, str]] = {
    0: {
        "key": "ok",
        "label": "执行成功",
        "en_label": "SUCCESS",
        "severity": "emerald",
        "description": "任务已顺利完成，没有发现异常问题。",
    },
    1: {
        "key": "failed",
        "label": "运行出错",
        "en_label": "ERROR",
        "severity": "crimson",
        "description": "任务运行过程中遇到错误，请查看下方错误摘要排查原因。",
    },
    2: {
        "key": "finding",
        "label": "查出待处理项",
        "en_label": "FINDING",
        "severity": "amber",
        "description": "检查已正常完成，并找出几项需要留意的提醒（不是系统故障）。",
    },
    75: {
        "key": "busy",
        "label": "系统正忙，稍后再试",
        "en_label": "LOCK_BUSY",
        "severity": "amber",
        "description": "已有任务正在写入，请等几秒再点，系统已自动跳过以防数据冲突。",
    },
    78: {
        "key": "blocked",
        "label": "当前为只读保护模式",
        "en_label": "SAFETY_BLOCKED",
        "severity": "crimson",
        "description": "当前处于安全只读模式，只能查看不能修改。如需在网页里操作，请按说明把挂载权限改成可读写并设置登录密码。",
    },
    124: {
        "key": "timeout",
        "label": "运行超时已取消",
        "en_label": "TIMEOUT",
        "severity": "crimson",
        "description": "任务等待时间过长，系统已自动取消并释放资源，稍后会自动重试。",
    },
}


def describe_exit_code(rc: int | None) -> dict[str, Any]:
    if rc is None:
        return {
            "rc": -1,
            "key": "unknown",
            "label": "暂无结果",
            "en_label": "UNKNOWN",
            "severity": "zinc",
            "description": "该任务尚无运行结果记录。",
        }
    info = EXIT_CODE_CATALOG.get(int(rc))
    if info:
        return {"rc": int(rc), **info}
    return {
        "rc": int(rc),
        "key": "failed",
        "label": "运行出错",
        "en_label": f"EXIT_{rc}",
        "severity": "crimson",
        "description": f"任务异常退出（技术代码 {rc}），请查看错误摘要排查。",
    }


def sanitize_text(text: str | None, max_len: int = 4000) -> str:
    """Strip emojis and redact any accidental credentials or signed URLs."""
    if not text:
        return ""
    cleaned = SENSITIVE_RE.sub("[已隐藏敏感内容]", str(text))
    cleaned = EMOJI_RE.sub("", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    if len(cleaned) > max_len:
        cleaned = cleaned[-max_len:]
    return cleaned.strip()
